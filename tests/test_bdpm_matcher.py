"""Exact-set BDPM matching, snapshot safety, and real-source structural regressions."""

from contextlib import closing
from dataclasses import asdict
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from drug_data_sync.bdpm.importer import import_compositions
from drug_data_sync.bdpm.matcher import BdpmCompositionMatcher, BdpmCompositionMatchResult
from drug_data_sync.bdpm.normalization import normalize_snapshot


def row(cis: str, substance: str, nature: str = 'SA', component: int = 1,
        form: str = 'comprimé') -> tuple[str, ...]:
    return cis, form, '00001', substance, '', '', nature, str(component)


class BdpmMatcherTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.source = self.root / 'source.txt'
        self.database = self.root / 'bdpm.sqlite'
        self.matcher = BdpmCompositionMatcher(self.database, snapshot_id='first')

    def prepare(self, rows: list[tuple[str, ...]], snapshot: str = 'first') -> None:
        self.source.write_text('\n'.join('\t'.join(r) for r in rows) + '\n', encoding='utf-8')
        import_compositions(self.source, self.database, snapshot_id=snapshot, encoding='utf-8')
        normalize_snapshot(self.database, snapshot)

    def test_simple_sa_and_normalization(self) -> None:
        self.prepare([row('00000001', "Bésilate d’amlodipine")])
        result = self.matcher.match(["  bésilate   d'amlodipine "])
        self.assertEqual(result.normalized_keys, ("BESILATE D'AMLODIPINE",))
        self.assertEqual(result.compatible_cis, ('00000001',))
        self.assertEqual(result.status, 'COMPATIBLE')
        self.assertEqual(result.diagnostics[0].components[0].sa_keys, result.normalized_keys)

    def test_ft_replaces_sa_without_inferred_salt_equivalence(self) -> None:
        self.prepare([row('1', 'SEL DE A'), row('1', 'A', 'FT')])
        self.assertEqual(self.matcher.match(['A']).compatible_cis, ('1',))
        by_salt = self.matcher.match(['SEL DE A'])
        self.assertEqual(by_salt.status, 'NO_COMPATIBLE_CIS')
        self.assertEqual(by_salt.diagnostics[0].extra_therapeutic_keys, ('A',))
        self.assertEqual(by_salt.diagnostics[0].missing_requested_keys, ('SEL DE A',))
        self.assertEqual(self.matcher.match(['A', 'SEL DE A']).compatible_cis, ())

    def test_no_inference_when_only_salt_is_stored(self) -> None:
        self.prepare([row('1', 'SEL DE A')])
        self.assertEqual(self.matcher.match(['A']).status, 'NO_CANDIDATES')

    def test_multiple_components_order_independence_and_input_duplicates(self) -> None:
        self.prepare([row('2', 'B', component=7), row('2', 'A')])
        forward = self.matcher.match(['A', 'B'])
        self.assertEqual(forward, self.matcher.match(['B', 'A']))
        self.assertEqual(forward.compatible_cis, ('2',))
        duplicated = self.matcher.match(['B', 'a', ' A ', 'A'])
        self.assertEqual(duplicated.normalized_keys, ('A', 'B'))
        self.assertEqual(duplicated.compatible_cis, forward.compatible_cis)
        self.assertEqual(duplicated.requested_substances, (' A ', 'A', 'B', 'a'))

    def test_mixed_sa_ft_multicomponent(self) -> None:
        self.prepare([row('1', 'SEL DE A'), row('1', 'A', 'FT'), row('1', 'B', component=2)])
        self.assertEqual(self.matcher.match(['B', 'A']).compatible_cis, ('1',))
        self.assertEqual(self.matcher.match(['SEL DE A', 'B']).status, 'NO_COMPATIBLE_CIS')

    def test_one_sa_multiple_ft_and_multiple_sa_one_ft(self) -> None:
        for index, (rows, request) in enumerate((
            ([row('1', 'COMPLEXE'), row('1', 'A', 'FT'), row('1', 'B', 'FT')], ['A', 'B']),
            ([row('1', 'A'), row('1', 'B'), row('1', 'FRACTION', 'FT')], ['FRACTION']),
        )):
            with self.subTest(request=request):
                snapshot = f'case-{index}'
                self.prepare(rows, snapshot)
                result = BdpmCompositionMatcher(self.database, snapshot_id=snapshot).match(request)
                self.assertEqual(result.compatible_cis, ('1',))
                self.assertEqual(result.diagnostics[0].issues, ())

    def test_multiple_sa_same_form_are_a_set_not_one_ingredient(self) -> None:
        self.prepare([row('1', 'A'), row('1', 'B')])
        self.assertEqual(self.matcher.match(['A', 'B']).compatible_cis, ('1',))
        self.assertEqual(self.matcher.match(['A']).status, 'NO_COMPATIBLE_CIS')

    def test_ft_only_component(self) -> None:
        self.prepare([row('1', 'A', 'FT')])
        self.assertEqual(self.matcher.match(['A']).compatible_cis, ('1',))

    def test_partial_and_superset_requests_are_rejected(self) -> None:
        self.prepare([row('1', 'A'), row('1', 'B', component=2)])
        partial = self.matcher.match(['A'])
        self.assertEqual(partial.status, 'NO_COMPATIBLE_CIS')
        self.assertEqual(partial.diagnostics[0].extra_therapeutic_keys, ('B',))
        superset = self.matcher.match(['A', 'B', 'C'])
        self.assertEqual(superset.compatible_cis, ())
        self.assertEqual(superset.diagnostics[0].missing_requested_keys, ('C',))

    def test_absent_and_substring_names_do_not_retrieve_candidates(self) -> None:
        self.prepare([row('1', 'ALPHA')])
        for request in (['ABSENT'], ['ALPH'], ['ALPHA PLUS']):
            with self.subTest(request=request):
                result = self.matcher.match(request)
                self.assertEqual(result.status, 'NO_CANDIDATES')
                self.assertEqual(result.diagnostics, ())

    def test_duplicate_rows_forms_and_repeated_keys_across_components(self) -> None:
        self.prepare([row('1', 'A'), row('1', 'A'), row('1', 'A', form='gélule'),
                      row('1', 'A', component=4)])
        result = self.matcher.match(['A', 'A'])
        self.assertEqual(result.compatible_cis, ('1',))
        self.assertEqual(result.diagnostics[0].nominal_therapeutic_keys, ('A',))

    def test_same_identity_sets_across_forms_are_not_automatically_atypical(self) -> None:
        self.prepare([row('1', key, nature, form=form) for form in ('poudre', 'solution')
                      for key, nature in [('SEL DE A', 'SA'), ('A', 'FT')]])
        self.assertEqual(self.matcher.match(['A']).compatible_cis, ('1',))

    def test_conflicting_multiform_sa_is_diagnosed_not_matched(self) -> None:
        self.prepare([row('1', 'A', form='poudre'), row('1', 'B', form='solution')])
        result = self.matcher.match(['A', 'B'])
        self.assertEqual(result.status, 'ATYPICAL_STRUCTURE')
        self.assertEqual(result.compatible_cis, ())
        diagnostic = result.diagnostics[0]
        self.assertEqual(diagnostic.nominal_therapeutic_keys, ('A', 'B'))
        self.assertEqual(diagnostic.issues[0].code, 'CONFLICTING_FORM_REPRESENTATIONS')
        self.assertEqual(diagnostic.issues[0].component_number, 1)
        self.assertEqual([f.form for f in diagnostic.issues[0].forms], ['poudre', 'solution'])
        with closing(sqlite3.connect(self.database)) as connection:
            raw_ids = {r[0] for r in connection.execute('SELECT id FROM bdpm_cis_compo_raw')}
        self.assertEqual(set(diagnostic.issues[0].raw_ids), raw_ids)

    def test_compartment_collision_does_not_hide_an_sa_under_an_unrelated_ft(self) -> None:
        self.prepare([row('1', 'SEL DE A', form='compartiment 1'),
                      row('1', 'A', 'FT', form='compartiment 1'),
                      row('1', 'B', form='compartiment 2')])
        result = self.matcher.match(['A'])
        self.assertEqual(result.status, 'ATYPICAL_STRUCTURE')
        self.assertEqual(result.compatible_cis, ())
        self.assertEqual(result.diagnostics[0].nominal_therapeutic_keys, ('A',))
        self.assertEqual(result.diagnostics[0].issues[0].forms[1].sa_keys, ('B',))

    def test_compatible_results_retain_atypical_candidate_diagnostics(self) -> None:
        self.prepare([row('2', 'A', form='poudre'), row('2', 'B', form='solution'),
                      row('1', 'A'), row('1', 'B', component=2)])
        result = self.matcher.match(['A', 'B'])
        self.assertEqual(result.status, 'COMPATIBLE')
        self.assertEqual(result.compatible_cis, ('1',))
        self.assertEqual([d.status for d in result.diagnostics], ['COMPATIBLE', 'ATYPICAL_STRUCTURE'])

    def test_unknown_type_anywhere_in_full_composition_blocks_compatibility(self) -> None:
        self.prepare([row('1', 'A'), row('1', 'B', 'XY', component=2)])
        result = self.matcher.match(['A'])
        self.assertEqual(result.status, 'ATYPICAL_STRUCTURE')
        self.assertEqual(result.diagnostics[0].issues[0].unexpected_types, ('XY',))
        self.assertEqual(self.matcher.match(['B']).status, 'NO_CANDIDATES')

    def test_empty_request_and_blank_normalized_keys_are_rejected(self) -> None:
        for request in ([], (), [''], [' \t '], ['A', ''], ['\u0301']):
            with self.subTest(request=request):
                with self.assertRaises(ValueError):
                    self.matcher.match(request)
        with self.assertRaises(ValueError):
            self.matcher.match('A')

    def test_snapshot_isolation_with_same_cis_in_two_versions(self) -> None:
        self.prepare([row('1', 'A'), row('2', 'C')])
        self.prepare([row('1', 'A'), row('1', 'B', component=2)], 'second')
        second = BdpmCompositionMatcher(self.database, snapshot_id='second')
        self.assertEqual(self.matcher.match(['A']).compatible_cis, ('1',))
        self.assertEqual(second.match(['A']).status, 'NO_COMPATIBLE_CIS')
        self.assertEqual(second.match(['A', 'B']).compatible_cis, ('1',))
        self.assertEqual(self.matcher.match(['A', 'B']).compatible_cis, ())
        self.assertEqual(second.match(['C']).status, 'NO_CANDIDATES')

    def test_snapshot_selection_and_missing_database_errors(self) -> None:
        with self.assertRaises(ValueError):
            BdpmCompositionMatcher(self.database, snapshot_id=' ')
        missing_db = self.root / 'missing.sqlite'
        with self.assertRaises(sqlite3.OperationalError):
            BdpmCompositionMatcher(missing_db, snapshot_id='first').match(['A'])
        self.assertFalse(missing_db.exists())
        self.prepare([row('1', 'A')])
        with self.assertRaisesRegex(ValueError, 'Snapshot not found'):
            BdpmCompositionMatcher(self.database, snapshot_id='absent').match(['A'])

    def test_missing_projection_fails_explicitly(self) -> None:
        self.source.write_text('\t'.join(row('1', 'A')) + '\n')
        import_compositions(self.source, self.database, snapshot_id='first')
        with self.assertRaisesRegex(ValueError, 'projection is missing'):
            self.matcher.match(['A'])
        normalize_snapshot(self.database, 'first')
        import_compositions(self.source, self.database, snapshot_id='first')
        with self.assertRaisesRegex(ValueError, 'No working rows'):
            self.matcher.match(['A'])

    def test_partial_projection_cannot_turn_subset_into_match(self) -> None:
        self.prepare([row('1', 'A'), row('1', 'B', component=2)])
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("DELETE FROM bdpm_compositions WHERE substance_key='B'")
        result = self.matcher.match(['A'])
        self.assertEqual(result.status, 'ATYPICAL_STRUCTURE')
        self.assertEqual(result.diagnostics[0].issues[0].code, 'MISSING_WORKING_ROWS')
        self.assertEqual(result.compatible_cis, ())

    def test_deterministic_order_and_json_and_read_only_preservation(self) -> None:
        self.prepare([row('9', 'A'), row('2', 'A'), row('1', 'A')])
        source_before, db_before = self.source.read_bytes(), self.database.read_bytes()
        first = self.matcher.match({'A'})
        self.assertEqual(first.compatible_cis, ('1', '2', '9'))
        self.assertEqual(first, self.matcher.match(['A']))
        self.assertEqual(json.dumps(asdict(first), sort_keys=True),
                         json.dumps(asdict(self.matcher.match(['A'])), sort_keys=True))
        self.assertEqual(self.source.read_bytes(), source_before)
        self.assertEqual(self.database.read_bytes(), db_before)

    def test_large_requests_and_many_candidates_are_batched(self) -> None:
        self.prepare([row(str(i), 'A') for i in range(1100)])
        request = ['A', *(f'X{i}' for i in range(1100))]
        result = self.matcher.match(request)
        self.assertEqual(len(result.diagnostics), 1100)
        self.assertEqual(result.status, 'NO_COMPATIBLE_CIS')
        self.assertEqual(len(self.matcher.match(['A']).compatible_cis), 1100)

    def test_query_indexes_exist_without_expanding_working_schema(self) -> None:
        self.prepare([row('1', 'A')])
        with closing(sqlite3.connect(self.database)) as connection:
            names = {r[0] for r in connection.execute("SELECT name FROM sqlite_master WHERE type='index'")}
            self.assertIn('bdpm_compositions_key_type_cis', names)
            self.assertIn('bdpm_raw_snapshot_cis', names)
            self.assertEqual([r[1] for r in connection.execute('PRAGMA table_info(bdpm_compositions)')],
                             ['id', 'cis', 'substance_key', 'composition_type', 'component_number'])


class BdpmRealStructureTests(unittest.TestCase):
    """Use selected rows from the tracked source; no local database prerequisite."""

    @classmethod
    def setUpClass(cls) -> None:
        directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(directory.cleanup)
        cls.database = Path(directory.name) / 'regression.sqlite'
        source = Path(__file__).resolve().parents[1] / 'raw_data/bdpm/CIS_COMPO_bdpm.txt'
        if not source.is_file():
            raise unittest.SkipTest('Requires official BDPM composition file; see docs/testing.md')
        selected = {'60004932', '60314272', '61428656', '62889478', '63337059', '69869147', '60928936'}
        data = b''.join(line for line in source.read_bytes().splitlines(keepends=True)
                        if line.split(b'\t', 1)[0].decode('ascii') in selected)
        subset = Path(directory.name) / 'subset.txt'
        subset.write_bytes(data)
        cls.snapshot = import_compositions(subset, cls.database).snapshot_id
        normalize_snapshot(cls.database, cls.snapshot)
        cls.matcher = BdpmCompositionMatcher(cls.database, snapshot_id=cls.snapshot)

    def test_real_metformine_sa_ft(self) -> None:
        self.assertEqual(self.matcher.match(['MÉTFORMINE', 'VILDAGLIPTINE']).compatible_cis, ('60004932',))
        self.assertEqual(self.matcher.match(['CHLORHYDRATE DE METFORMINE', 'VILDAGLIPTINE']).status, 'NO_COMPATIBLE_CIS')

    def test_real_sacubitril_valsartan_multiple_ft(self) -> None:
        result = self.matcher.match(['SACUBITRIL', 'VALSARTAN'])
        self.assertEqual(result.compatible_cis, ('61428656',))
        self.assertEqual(len(result.diagnostics[0].components[0].sa_keys), 1)
        self.assertEqual(result.diagnostics[0].components[0].ft_keys, ('SACUBITRIL', 'VALSARTAN'))
        self.assertEqual(self.matcher.match(['VALSARTAN']).status, 'NO_COMPATIBLE_CIS')

    def test_real_multiple_sa_single_ft_same_form(self) -> None:
        result = self.matcher.match(['ACIDE GADOTERIQUE'])
        self.assertEqual(result.compatible_cis, ('60314272',))
        self.assertEqual(result.diagnostics[0].components[0].sa_keys, ('DOTA', 'OXYDE DE GADOLINIUM'))

    def test_real_multiform_same_substances_remain_compatible(self) -> None:
        result = self.matcher.match(['LÉVONORGESTREL', 'ÉTHINYLESTRADIOL'])
        self.assertEqual(result.compatible_cis, ('60928936',))

    def test_all_three_real_conflicting_form_groups_are_exposed(self) -> None:
        # Nominal requests are constructed only to exercise the matcher regression.
        # They are not pharmaceutical identity assertions about these CIS.
        before = hashlib.sha256(self.database.read_bytes()).hexdigest()
        for cis in ('62889478', '63337059', '69869147'):
            with self.subTest(cis=cis):
                with closing(sqlite3.connect(self.database)) as connection:
                    rows = connection.execute('SELECT substance_key,composition_type,component_number '
                                              'FROM bdpm_compositions WHERE cis=?', (cis,)).fetchall()
                groups: dict[int, dict[str, set[str]]] = {}
                for key, nature, component in rows:
                    groups.setdefault(component, {'SA': set(), 'FT': set()})[nature].add(key)
                nominal = {key for group in groups.values() for key in (group['FT'] or group['SA'])}
                result: BdpmCompositionMatchResult = self.matcher.match(nominal)
                diagnostic = next(d for d in result.diagnostics if d.cis == cis)
                self.assertEqual(diagnostic.status, 'ATYPICAL_STRUCTURE')
                self.assertNotIn(cis, result.compatible_cis)
                self.assertEqual(diagnostic.issues[0].code, 'CONFLICTING_FORM_REPRESENTATIONS')
        self.assertEqual(hashlib.sha256(self.database.read_bytes()).hexdigest(), before)


if __name__ == '__main__':
    unittest.main()
