"""RAW metadata enrichment retains all compatible CIS without metadata-based ranking."""

from contextlib import closing
from dataclasses import FrozenInstanceError, astuple
from pathlib import Path
import sqlite3
import tempfile
import unittest

from drug_data_sync.bdpm.cis_repository import BdpmCisRepository
from drug_data_sync.bdpm.importer import CIS_COLUMNS, import_cis, import_compositions
from drug_data_sync.bdpm.matcher import BdpmCompositionMatcher
from drug_data_sync.bdpm.normalization import normalize_snapshot


def medicine(cis: str, *, name: str = ' NOM IDENTIQUE é ', form: str = ' comprimé ',
             route: str = 'intramusculaire;intraveineuse;orale',
             authorization: str = ' Autorisation active ', commercialization: str = ' commercialisé ',
             availability: str = '', monitoring: str = ' Non ') -> tuple[str, ...]:
    return (cis, name, form, route, authorization, ' procédure source ', commercialization,
            ' date source 01/02/2003 ', availability, '', ' TITULAIRE (FRANCE) ', monitoring)


ROWS = [medicine('00000003', form='solution', route='intraveineuse', authorization='abrogée',
                 commercialization='non commercialisé', availability=' avertissement ', monitoring='Oui'),
        medicine('00000001'),
        medicine('00000002', form='gélule', route='orale', authorization='retirée',
                 commercialization='arrêt de commercialisation')]


class BdpmCisRepositoryTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.database = self.root / 'bdpm.sqlite'
        self.source = self.root / 'CIS_bdpm.txt'
        self.prepare(ROWS)
        self.repository = BdpmCisRepository(self.database, snapshot_id='first')

    def prepare(self, rows: list[tuple[str, ...]], snapshot: str = 'first') -> None:
        self.source.write_bytes(('\r\n'.join('\t'.join(r) for r in rows) + '\r\n').encode('cp1252'))
        import_cis(self.source, self.database, snapshot_id=snapshot)

    def test_get_preserves_every_raw_field_exactly(self) -> None:
        result = self.repository.get('00000001')
        self.assertEqual(result.snapshot_id, 'first')
        self.assertEqual(result.missing_cis, ())
        self.assertEqual(len(result.candidates), 1)
        self.assertEqual(astuple(result.candidates[0]), ROWS[1])
        self.assertEqual(result.candidates[0].route, 'intramusculaire;intraveineuse;orale')
        self.assertEqual(result.candidates[0].authorization_date, ' date source 01/02/2003 ')
        self.assertEqual(result.candidates[0].availability_status, '')
        self.assertEqual(result.candidates[0].european_authorization_number, '')

    def test_batch_is_deterministic_and_deduplicates_identifiers_only(self) -> None:
        result = self.repository.get_many(['00000003', '00000001', '00000002', '00000003'])
        self.assertEqual(tuple(c.cis for c in result.candidates), ('00000001', '00000002', '00000003'))
        self.assertEqual(result, self.repository.get_many({'00000002', '00000003', '00000001'}))
        self.assertEqual(len({c.name for c in result.candidates}), 1)
        self.assertEqual(result.missing_cis, ())

    def test_all_regulatory_commercial_and_form_variants_remain_present(self) -> None:
        result = self.repository.get_many([r[0] for r in ROWS])
        self.assertEqual(len(result.candidates), 3)
        self.assertEqual({c.form for c in result.candidates}, {r[2] for r in ROWS})
        self.assertEqual({c.route for c in result.candidates}, {r[3] for r in ROWS})
        self.assertIn('abrogée', {c.authorization_status for c in result.candidates})
        self.assertIn('retirée', {c.authorization_status for c in result.candidates})
        self.assertIn('non commercialisé', {c.commercialization_status for c in result.candidates})
        self.assertIn('Oui', {c.enhanced_monitoring for c in result.candidates})
        self.assertIn(' avertissement ', {c.availability_status for c in result.candidates})

    def test_missing_cis_are_reported_alongside_found_candidates(self) -> None:
        result = self.repository.get_many(['missing-b', '00000001', 'missing-a', 'missing-b'])
        self.assertEqual(tuple(c.cis for c in result.candidates), ('00000001',))
        self.assertEqual(result.missing_cis, ('missing-a', 'missing-b'))
        self.assertEqual(self.repository.get('absent').missing_cis, ('absent',))
        self.assertEqual(self.repository.get('absent').candidates, ())

    def test_empty_batch_returns_empty_result_after_validation(self) -> None:
        result = self.repository.get_many([])
        self.assertEqual(result.candidates, ())
        self.assertEqual(result.missing_cis, ())
        self.assertEqual(result.snapshot_id, 'first')

    def test_snapshot_isolation_for_same_cis_with_different_metadata(self) -> None:
        self.prepare([medicine('00000001', name='Autre version'), medicine('00000004')], 'second')
        other = BdpmCisRepository(self.database, snapshot_id='second')
        self.assertEqual(self.repository.get('00000001').candidates[0].name, ROWS[1][1])
        self.assertEqual(other.get('00000001').candidates[0].name, 'Autre version')
        self.assertEqual(other.get('00000002').missing_cis, ('00000002',))
        self.assertEqual(self.repository.get('00000004').missing_cis, ('00000004',))

    def test_unknown_snapshot_rejected_even_for_empty_batch(self) -> None:
        other = BdpmCisRepository(self.database, snapshot_id='unknown')
        for ids in ([], ['00000001']):
            with self.subTest(ids=ids), self.assertRaisesRegex(ValueError, 'Snapshot not found'):
                other.get_many(ids)
        with self.assertRaises(ValueError):
            BdpmCisRepository(self.database, snapshot_id=' ')

    def test_composition_only_snapshot_rejected_even_if_other_snapshot_has_cis(self) -> None:
        compo = self.root / 'CIS_COMPO_bdpm.txt'
        compo.write_text('00000001\tcomprimé\t00001\tA\t\t\tSA\t1\n', encoding='cp1252')
        import_compositions(compo, self.database, snapshot_id='compo-only')
        other = BdpmCisRepository(self.database, snapshot_id='compo-only')
        for ids in ([], ['00000001']):
            with self.subTest(ids=ids), self.assertRaisesRegex(ValueError, 'CIS_bdpm.txt has not been imported'):
                other.get_many(ids)

    def test_source_provenance_checked_on_every_call_not_inferred_from_raw_rows(self) -> None:
        self.assertEqual(len(self.repository.get('00000001').candidates), 1)
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("DELETE FROM bdpm_snapshot_source WHERE source_file='CIS_bdpm.txt'")
        with self.assertRaisesRegex(ValueError, 'CIS_bdpm.txt has not been imported'):
            self.repository.get('00000001')

    def test_deleted_metadata_rows_are_missing_without_invented_replacements(self) -> None:
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute('DELETE FROM bdpm_cis_raw')
        result = self.repository.get_many(['00000001', '00000002'])
        self.assertEqual(result.candidates, ())
        self.assertEqual(result.missing_cis, ('00000001', '00000002'))

    def test_no_dependency_on_composition_tables(self) -> None:
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute('DROP TABLE bdpm_cis_compo_raw')
        self.assertEqual(len(self.repository.get('00000001').candidates), 1)

    def test_technical_id_and_insertion_order_do_not_affect_results(self) -> None:
        requested = [r[0] for r in ROWS]
        before = self.repository.get_many(requested)
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute('DELETE FROM bdpm_cis_raw')
            for row_id, fields in zip((901, -20, 17), reversed(ROWS)):
                connection.execute('INSERT INTO bdpm_cis_raw (id,snapshot_id,' + ','.join(CIS_COLUMNS)
                                   + ') VALUES (' + ','.join('?' for _ in range(14)) + ')',
                                   (row_id, 'first', *fields))
        self.assertEqual(self.repository.get_many(list(reversed(requested))), before)

    def test_database_schema_rows_and_input_file_remain_unchanged(self) -> None:
        db_before, source_before = self.database.read_bytes(), self.source.read_bytes()
        self.repository.get('00000001')
        self.repository.get_many([r[0] for r in ROWS] + ['missing'])
        self.assertEqual(self.database.read_bytes(), db_before)
        self.assertEqual(self.source.read_bytes(), source_before)

    def test_result_and_candidates_are_immutable(self) -> None:
        result = self.repository.get('00000001')
        with self.assertRaises(FrozenInstanceError):
            setattr(result, 'missing_cis', ('other',))
        with self.assertRaises(FrozenInstanceError):
            setattr(result.candidates[0], 'name', 'changed')

    def test_exact_parameterized_identifiers_without_trimming_or_name_matching(self) -> None:
        injection = "00000001') OR 1=1; --"
        values = [injection, ' 00000001 ', ROWS[1][1]]
        result = self.repository.get_many(values)
        self.assertEqual(result.candidates, ())
        self.assertEqual(result.missing_cis, tuple(sorted(values)))

    def test_large_batch_beyond_sqlite_traditional_parameter_limit(self) -> None:
        rows = [medicine(f'{i:08d}') for i in range(1100)]
        self.prepare(rows, 'large')
        result = BdpmCisRepository(self.database, snapshot_id='large').get_many(
            [r[0] for r in reversed(rows)] + ['99999999'])
        self.assertEqual(tuple(c.cis for c in result.candidates), tuple(r[0] for r in rows))
        self.assertEqual(result.missing_cis, ('99999999',))

    def test_missing_database_not_created_and_invalid_input_rejected(self) -> None:
        path = self.root / 'missing.sqlite'
        with self.assertRaises(sqlite3.OperationalError):
            BdpmCisRepository(path, snapshot_id='first').get('00000001')
        self.assertFalse(path.exists())
        for value in ('', '  '):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.repository.get(value)
        with self.assertRaises(ValueError):
            self.repository.get_many('00000001')

    def test_matcher_integration_retains_all_compatible_metadata_and_reports_missing(self) -> None:
        extra = [medicine('00000004', form='poudre', route='cutanée', authorization='archivée'),
                 medicine('00000005', form='solution', route='nasale'), medicine('00000006'), medicine('00000007')]
        self.prepare([*ROWS, *extra], 'integrated')
        compo = self.root / 'CIS_COMPO_bdpm.txt'
        # Six A-compatible CIS, one with absent metadata. A+B and B are not admissible for A.
        rows = [(cis, 'comprimé', '00001', 'A', '', '', 'SA', '1')
                for cis in ('00000001', '00000002', '00000003', '00000004', '00000005', '00000099', '00000006')]
        rows.extend([('00000006', 'comprimé', '00002', 'B', '', '', 'SA', '2'),
                     ('00000007', 'comprimé', '00002', 'B', '', '', 'SA', '1')])
        compo.write_bytes(('\r\n'.join('\t'.join(r) for r in rows) + '\r\n').encode('cp1252'))
        import_compositions(compo, self.database, snapshot_id='integrated')
        normalize_snapshot(self.database, 'integrated')
        db_before = self.database.read_bytes()
        matcher = BdpmCompositionMatcher(self.database, snapshot_id='integrated')
        match = matcher.match(['A'])
        result = BdpmCisRepository(self.database, snapshot_id=match.snapshot_id).get_many(match.compatible_cis)
        expected = ('00000001', '00000002', '00000003', '00000004', '00000005')
        self.assertEqual(tuple(c.cis for c in result.candidates), expected)
        self.assertEqual(result.missing_cis, ('00000099',))
        self.assertEqual(match.compatible_cis, (*expected, '00000099'))
        self.assertEqual(matcher.match(['A']), match)
        self.assertEqual(len({c.name for c in result.candidates}), 1)
        self.assertEqual(self.database.read_bytes(), db_before)


if __name__ == '__main__':
    unittest.main()
