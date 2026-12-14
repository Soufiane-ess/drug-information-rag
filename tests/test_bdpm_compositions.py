"""Source-faithful import and deliberately minimal, offline BDPM projection."""

from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from drug_data_sync.ammps.normalization import ingredient_key
from drug_data_sync.bdpm.importer import CIS_COLUMNS, RAW_COLUMNS, create_schema, import_cis, import_compositions
from drug_data_sync.bdpm.normalization import normalize_snapshot


# Synthetic structural examples, not pharmaceutical assertions about a real CIS.
ROWS = [
    ('00000001', ' comprimé ', '00258', '  Chlorhydrate de métformine  ', '1000 mg', 'un comprimé', 'SA', ' 02 '),
    ('00000001', 'comprimé', '04442', 'Métformine', '780 mg', 'un comprimé', 'FT', '2'),
    ('00000001', 'comprimé', '12345', "Bésilate d’amlodipine", '10 mg', 'un comprimé', 'SA', '3'),
    ('00000002', 'granules', '05319', 'Souche homéopathique', '4CH', '', 'SA', '7'),
    ('00000002', 'poudre', '00763', 'AUTRE SOUCHE', '6 DH 33%', '1 ml', 'SA', '8'),
    ('00000002', 'solution', '08541', 'COMBINAISON', '2CH à 30CH et 4DH à 60DH', ' 1 ml ', 'SA', '9'),
    ('00000001', 'gélule', '04442', 'Métformine', 'other source text', '', 'FT', '2'),
]


class BDPMCompositionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.source = self.root/'CIS_COMPO_bdpm.txt'
        self.database = self.root/'bdpm.sqlite'
        self.write_source(ROWS)

    def write_source(self, rows, *, path=None, encoding='cp1252'):
        target = path or self.source
        target.write_bytes(('\r\n'.join('\t'.join(r) for r in rows)+'\r\n').encode(encoding))
        return target

    def query(self, sql, parameters=()):
        with closing(sqlite3.connect(self.database)) as connection:
            return connection.execute(sql, parameters).fetchall()

    def raw_rows(self):
        return self.query(f'SELECT {", ".join(RAW_COLUMNS)} FROM bdpm_cis_compo_raw ORDER BY id')

    def test_raw_import_preserves_all_source_fields_exactly(self):
        report = import_compositions(self.source, self.database)
        self.assertCountEqual(self.raw_rows(), ROWS)
        self.assertEqual(report.rows, len(ROWS))
        self.assertEqual(report.snapshot_id, hashlib.sha256(self.source.read_bytes()).hexdigest())
        self.assertEqual(report.source_sha256, report.snapshot_id)
        columns = [r[1] for r in self.query('PRAGMA table_info(bdpm_cis_compo_raw)')]
        self.assertEqual(columns, ['id', 'snapshot_id', *RAW_COLUMNS])
        self.assertEqual(self.query('SELECT source_path, encoding FROM bdpm_snapshot'),
                         [(str(self.source.resolve()), 'cp1252')])
        self.assertEqual(self.query("SELECT name FROM sqlite_master WHERE name='bdpm_compositions'"), [])

    def test_projection_reuses_resolver_key_without_salt_or_strength_inference(self):
        report = import_compositions(self.source, self.database)
        before = self.raw_rows()
        normalized = normalize_snapshot(self.database, report.snapshot_id)
        self.assertEqual(normalized.rows, len(ROWS))
        self.assertEqual(normalized.unexpected_composition_types, {})
        expected = [(r[0], ingredient_key(r[3]), r[6], int(r[7])) for r in ROWS]
        actual = self.query('SELECT cis, substance_key, composition_type, component_number '
                            'FROM bdpm_compositions ORDER BY id')
        self.assertCountEqual(actual, expected)
        keys = {r[1] for r in actual}
        self.assertIn('CHLORHYDRATE DE METFORMINE', keys)
        self.assertIn('METFORMINE', keys)
        self.assertIn("BESILATE D'AMLODIPINE", keys)
        self.assertEqual(self.raw_rows(), before)

    def test_sa_ft_share_a_component_without_merging_rows_or_deduplicating_forms(self):
        report = import_compositions(self.source, self.database)
        normalize_snapshot(self.database, report.snapshot_id)
        rows = self.query("SELECT composition_type, component_number, typeof(component_number) "
                          "FROM bdpm_compositions WHERE cis='00000001' ORDER BY id")
        self.assertCountEqual(rows, [('SA', 2, 'integer'), ('FT', 2, 'integer'),
                                ('SA', 3, 'integer'), ('FT', 2, 'integer')])
        self.assertEqual(self.query('SELECT id FROM bdpm_compositions ORDER BY id'),
                         self.query('SELECT id FROM bdpm_cis_compo_raw ORDER BY id'))

    def test_working_schema_has_only_the_five_intended_fields_and_raw_foreign_key(self):
        report = import_compositions(self.source, self.database)
        normalize_snapshot(self.database, report.snapshot_id)
        columns = self.query('PRAGMA table_info(bdpm_compositions)')
        self.assertEqual([(r[1], r[2]) for r in columns], [
            ('id', 'INTEGER'), ('cis', 'TEXT'), ('substance_key', 'TEXT'),
            ('composition_type', 'TEXT'), ('component_number', 'INTEGER')])
        fk = self.query('PRAGMA foreign_key_list(bdpm_compositions)')[0]
        self.assertEqual((fk[2], fk[3], fk[4], fk[6]), ('bdpm_cis_compo_raw', 'id', 'id', 'CASCADE'))
        self.assertEqual(self.query('PRAGMA foreign_key_check'), [])

    def test_unknown_composition_types_are_preserved_and_reported(self):
        rows = [(*ROWS[0][:6], 'XY', '1'), (*ROWS[1][:6], ' SA ', '2'), (*ROWS[2][:6], '', '3')]
        self.write_source(rows)
        report = import_compositions(self.source, self.database)
        summary = normalize_snapshot(self.database, report.snapshot_id)
        self.assertEqual(summary.unexpected_composition_types, {'': 1, ' SA ': 1, 'XY': 1})
        self.assertCountEqual(self.query('SELECT composition_type FROM bdpm_compositions'),
                         [('XY',), (' SA ',), ('',)])

    def test_homeopathic_dosage_and_percentages_are_not_interpreted(self):
        report = import_compositions(self.source, self.database)
        normalize_snapshot(self.database, report.snapshot_id)
        self.assertCountEqual(self.query("SELECT strength FROM bdpm_cis_compo_raw WHERE cis='00000002'"),
                         [('4CH',), ('6 DH 33%',), ('2CH à 30CH et 4DH à 60DH',)])
        self.assertCountEqual(self.query("SELECT component_number FROM bdpm_compositions WHERE cis='00000002'"),
                         [(7,), (8,), (9,)])

    def test_normalization_is_repeatable_and_does_not_mutate_raw_or_metadata(self):
        report = import_compositions(self.source, self.database)
        raw_before = self.query('SELECT * FROM bdpm_cis_compo_raw ORDER BY id')
        metadata_before = self.query('SELECT * FROM bdpm_snapshot')
        first = normalize_snapshot(self.database, report.snapshot_id)
        working = self.query('SELECT * FROM bdpm_compositions ORDER BY id')
        self.assertEqual(normalize_snapshot(self.database, report.snapshot_id), first)
        self.assertEqual(self.query('SELECT * FROM bdpm_compositions ORDER BY id'), working)
        self.assertEqual(self.query('SELECT * FROM bdpm_cis_compo_raw ORDER BY id'), raw_before)
        self.assertEqual(self.query('SELECT * FROM bdpm_snapshot'), metadata_before)

    def test_reimport_clears_only_its_dependent_projection(self):
        first = import_compositions(self.source, self.database, snapshot_id='first')
        second_source = self.write_source([ROWS[0]], path=self.root/'second.txt')
        import_compositions(second_source, self.database, snapshot_id='second')
        normalize_snapshot(self.database, 'first')
        normalize_snapshot(self.database, 'second')
        raw = self.query(f'SELECT snapshot_id, {", ".join(RAW_COLUMNS)} FROM bdpm_cis_compo_raw')
        metadata = self.query('SELECT * FROM bdpm_snapshot ORDER BY id')
        other = self.query('''SELECT w.* FROM bdpm_compositions w JOIN bdpm_cis_compo_raw r ON r.id=w.id
                             WHERE r.snapshot_id='second' ''')
        self.assertEqual(import_compositions(self.source, self.database, snapshot_id='first'), first)
        self.assertCountEqual(self.query(f'SELECT snapshot_id, {", ".join(RAW_COLUMNS)} FROM bdpm_cis_compo_raw'), raw)
        self.assertEqual(self.query('SELECT * FROM bdpm_snapshot ORDER BY id'), metadata)
        self.assertEqual(self.query('SELECT * FROM bdpm_compositions'), other)
        normalize_snapshot(self.database, 'first')
        self.assertEqual(len(self.query('SELECT * FROM bdpm_compositions')), len(ROWS)+1)

    def test_default_content_versions_are_isolated_and_label_collisions_fail(self):
        first = import_compositions(self.source, self.database)
        second_source = self.write_source([ROWS[0]], path=self.root/'second.txt')
        second = import_compositions(second_source, self.database)
        self.assertNotEqual(first.snapshot_id, second.snapshot_id)
        normalize_snapshot(self.database, second.snapshot_id)
        self.assertEqual(len(self.query('SELECT * FROM bdpm_compositions')), 1)
        with self.assertRaisesRegex(ValueError, 'different source bytes or encoding'):
            import_compositions(second_source, self.database, snapshot_id=first.snapshot_id)
        self.assertEqual(len(self.query('SELECT * FROM bdpm_cis_compo_raw')), len(ROWS)+1)

    def test_malformed_source_is_rejected_without_replacing_previous_data(self):
        report = import_compositions(self.source, self.database)
        normalize_snapshot(self.database, report.snapshot_id)
        before = self.database.read_bytes()
        for text in ('only\ttwo\n', '\n', '', '\t'.join(ROWS[0])+'\textra\n'):
            with self.subTest(text=text):
                self.source.write_bytes(text.encode('cp1252'))
                with self.assertRaises(ValueError):
                    import_compositions(self.source, self.database)
                self.assertEqual(self.database.read_bytes(), before)

    def test_encoding_is_strict_and_explicit(self):
        self.write_source(ROWS, encoding='utf-8')
        report = import_compositions(self.source, self.database, encoding='utf-8')
        self.assertCountEqual(self.raw_rows(), ROWS)
        with self.assertRaisesRegex(ValueError, 'different source bytes or encoding'):
            import_compositions(self.source, self.database, snapshot_id=report.snapshot_id)
        bad = self.root/'bad.txt'
        bad.write_bytes(b'\x81')  # undefined in CP1252, never replaced with a guessed character
        with self.assertRaises(UnicodeDecodeError):
            import_compositions(bad, self.database)

    def test_invalid_component_numbers_remain_in_raw_but_cannot_enter_working(self):
        for value in ('', '0', '-1', '1.5', 'SA', '١', str(2**63)):
            with self.subTest(component=value):
                self.write_source([(*ROWS[0][:7], value)], encoding='utf-8')
                report = import_compositions(self.source, self.database, encoding='utf-8')
                with self.assertRaisesRegex(ValueError, 'component number'):
                    normalize_snapshot(self.database, report.snapshot_id)
                self.assertEqual(self.query('SELECT component_number FROM bdpm_cis_compo_raw '
                                            'WHERE snapshot_id=?', (report.snapshot_id,)), [(value,)])

    def test_blank_identity_is_raw_only(self):
        for position in (0, 3):
            row = list(ROWS[0])
            row[position] = ' '
            self.write_source([row])
            report = import_compositions(self.source, self.database)
            with self.assertRaisesRegex(ValueError, 'must not be blank'):
                normalize_snapshot(self.database, report.snapshot_id)

    def test_normalization_rolls_back_replacement_on_sql_failure(self):
        report = import_compositions(self.source, self.database)
        normalize_snapshot(self.database, report.snapshot_id)
        before = self.query('SELECT * FROM bdpm_compositions ORDER BY id')
        second_id = before[1][0]
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute(f'''CREATE TRIGGER fail_working BEFORE INSERT ON bdpm_compositions
                WHEN NEW.id={second_id} BEGIN SELECT RAISE(ABORT, 'controlled failure'); END''')
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'controlled failure'):
            normalize_snapshot(self.database, report.snapshot_id)
        self.assertEqual(self.query('SELECT * FROM bdpm_compositions ORDER BY id'), before)

    def test_raw_reimport_rolls_back_raw_and_working_on_sql_failure(self):
        report = import_compositions(self.source, self.database)
        normalize_snapshot(self.database, report.snapshot_id)
        before = self.query('SELECT * FROM bdpm_compositions ORDER BY id')
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute('''CREATE TRIGGER fail_raw BEFORE INSERT ON bdpm_cis_compo_raw
                WHEN NEW.substance='Métformine' BEGIN SELECT RAISE(ABORT, 'controlled failure'); END''')
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'controlled failure'):
            import_compositions(self.source, self.database)
        self.assertCountEqual(self.raw_rows(), ROWS)
        self.assertEqual(self.query('SELECT * FROM bdpm_compositions ORDER BY id'), before)

    def test_unknown_snapshot_and_missing_database_are_configuration_errors(self):
        import_compositions(self.source, self.database)
        with self.assertRaisesRegex(ValueError, 'Snapshot not found'):
            normalize_snapshot(self.database, 'missing')
        missing = self.root/'missing.sqlite'
        with self.assertRaises(sqlite3.OperationalError):
            normalize_snapshot(missing, 'anything')
        self.assertFalse(missing.exists())

    def test_cli_import_and_normalization_are_separate(self):
        imported = subprocess.run([sys.executable, '-m', 'drug_data_sync.bdpm', 'import', str(self.source),
                                   str(self.database), '--snapshot', 'cli'], capture_output=True, text=True)
        self.assertEqual(imported.returncode, 0, imported.stderr)
        self.assertEqual(json.loads(imported.stdout)['rows'], len(ROWS))
        normalized = subprocess.run([sys.executable, '-m', 'drug_data_sync.bdpm', 'normalize',
                                     str(self.database), '--snapshot', 'cli'], capture_output=True, text=True)
        self.assertEqual(normalized.returncode, 0, normalized.stderr)
        self.assertEqual(json.loads(normalized.stdout)['unexpected_composition_types'], {})
        failed = subprocess.run([sys.executable, '-m', 'drug_data_sync.bdpm', 'normalize', str(self.database)],
                                capture_output=True, text=True)
        self.assertEqual(failed.returncode, 2)

# Deliberately distinct values in all twelve positions; RAW must not interpret them.
CIS_ROWS = [
    ('00000001', ' ÉCHANTILLON œ, solution ', ' solution injectable ',
     'intramusculaire;intraveineuse;orale', ' Autorisation active ', ' Nationale ',
     ' Déclaration de commercialisation ', '01/02/2003', ' Statut X ',
     ' EU/1/00/001 ', ' TITULAIRE (FRANCE) ', ' Non '),
    ('00000002', 'AUTRE MÉDICAMENT', 'comprimé', 'orale', 'A', 'P', 'C', 'date source', '', '', 'H', 'Oui'),
]


class BDPMCisImportTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.source = self.root / 'CIS_bdpm.txt'
        self.database = self.root / 'bdpm.sqlite'
        self.source.write_bytes(('\r\n'.join('\t'.join(r) for r in CIS_ROWS) + '\r\n').encode('cp1252'))

    def query(self, sql, parameters=()):
        with closing(sqlite3.connect(self.database)) as connection:
            return connection.execute(sql, parameters).fetchall()

    def test_twelve_column_mapping_cp1252_and_exact_source_values(self):
        before = self.source.read_bytes()
        result = import_cis(self.source, self.database)
        self.assertEqual(result.rows, len(CIS_ROWS))
        self.assertEqual(result.snapshot_id, hashlib.sha256(before).hexdigest())
        self.assertCountEqual(self.query(f'SELECT {", ".join(CIS_COLUMNS)} FROM bdpm_cis_raw'), CIS_ROWS)
        self.assertEqual(self.query('SELECT route FROM bdpm_cis_raw WHERE cis=?', ('00000001',)),
                         [('intramusculaire;intraveineuse;orale',)])
        self.assertEqual(self.query('SELECT availability_status,european_authorization_number '
                                   'FROM bdpm_cis_raw WHERE cis=?', ('00000002',)), [('', '')])
        self.assertEqual(self.source.read_bytes(), before)

    def test_raw_schemas_have_only_technical_ids_snapshot_and_source_fields(self):
        import_cis(self.source, self.database)
        for table, fields in (('bdpm_cis_raw', CIS_COLUMNS), ('bdpm_cis_compo_raw', RAW_COLUMNS)):
            columns = [r[1] for r in self.query(f'PRAGMA table_info({table})')]
            self.assertEqual(columns, ['id', 'snapshot_id', *fields])
            self.assertNotIn('source_line', columns)
            self.assertFalse(any(c.endswith('_raw') for c in columns))
        self.assertEqual(self.query("SELECT name FROM sqlite_master WHERE name IN ('bdpm_cis','bdpm_compositions')"), [])
        self.assertEqual(self.query('PRAGMA foreign_key_list(bdpm_cis_raw)')[0][2:5],
                         ('bdpm_snapshot', 'snapshot_id', 'id'))

    def test_snapshot_isolation_and_repeat_import(self):
        import_cis(self.source, self.database, snapshot_id='first')
        alternate = self.root / 'alternate.txt'
        alternate.write_bytes(('\t'.join(CIS_ROWS[1]) + '\r\n').encode('cp1252'))
        import_cis(alternate, self.database, snapshot_id='second')
        second_before = self.query("SELECT * FROM bdpm_cis_raw WHERE snapshot_id='second'")
        metadata_before = self.query('SELECT * FROM bdpm_snapshot_source ORDER BY snapshot_id,source_file')
        import_cis(self.source, self.database, snapshot_id='first')
        self.assertCountEqual(self.query(f'SELECT {", ".join(CIS_COLUMNS)} FROM bdpm_cis_raw WHERE snapshot_id=?',
                                         ('first',)), CIS_ROWS)
        self.assertEqual(self.query("SELECT * FROM bdpm_cis_raw WHERE snapshot_id='second'"), second_before)
        self.assertEqual(self.query('SELECT * FROM bdpm_snapshot_source ORDER BY snapshot_id,source_file'), metadata_before)

    def test_two_sources_share_snapshot_in_either_import_order(self):
        compo = self.root / 'composition.txt'
        compo.write_bytes(('\r\n'.join('\t'.join(r) for r in ROWS) + '\r\n').encode('cp1252'))
        for cis_first in (False, True):
            with self.subTest(cis_first=cis_first):
                db = self.root / f'{cis_first}.sqlite'
                if cis_first:
                    import_cis(self.source, db, snapshot_id='shared')
                import_compositions(compo, db, snapshot_id='shared')
                normalize_snapshot(db, 'shared')
                with closing(sqlite3.connect(db)) as connection:
                    working = connection.execute('SELECT * FROM bdpm_compositions ORDER BY id').fetchall()
                import_cis(self.source, db, snapshot_id='shared')
                with closing(sqlite3.connect(db)) as connection:
                    self.assertEqual(connection.execute('SELECT * FROM bdpm_compositions ORDER BY id').fetchall(), working)
                    self.assertEqual(connection.execute('SELECT COUNT(*) FROM bdpm_snapshot').fetchone()[0], 1)
                    sources = connection.execute('SELECT source_file,source_sha256 FROM bdpm_snapshot_source '
                                                 'ORDER BY source_file').fetchall()
                    self.assertEqual(dict(sources), {
                        'CIS_bdpm.txt': hashlib.sha256(self.source.read_bytes()).hexdigest(),
                        'CIS_COMPO_bdpm.txt': hashlib.sha256(compo.read_bytes()).hexdigest(),
                    })
                    self.assertEqual(connection.execute('PRAGMA foreign_key_check').fetchall(), [])

    def test_hash_and_decoder_collision_is_per_file_and_atomic(self):
        import_cis(self.source, self.database, snapshot_id='first')
        before = self.database.read_bytes()
        alternate = self.root / 'alternate.txt'
        alternate.write_bytes(('\t'.join(CIS_ROWS[1]) + '\r\n').encode('cp1252'))
        for path, encoding in ((alternate, 'cp1252'), (self.source, 'latin1')):
            with self.subTest(path=path, encoding=encoding):
                with self.assertRaisesRegex(ValueError, 'different source bytes or encoding'):
                    import_cis(path, self.database, snapshot_id='first', encoding=encoding)
                self.assertEqual(self.database.read_bytes(), before)

    def test_malformed_or_empty_source_and_strict_decoder_fail_without_writes(self):
        import_cis(self.source, self.database, snapshot_id='first')
        before = self.database.read_bytes()
        for data in (b'', b'\r\n', b'only\ttwo\r\n', b'\t'.join([b'x'] * 13) + b'\r\n', b'\x81'):
            self.source.write_bytes(data)
            with self.subTest(data=data):
                with self.assertRaises(ValueError):
                    import_cis(self.source, self.database)
                self.assertEqual(self.database.read_bytes(), before)

    def test_duplicate_cis_rejected_atomically_not_silently_dropped(self):
        import_cis(self.source, self.database, snapshot_id='first')
        before = self.database.read_bytes()
        duplicate = '\t'.join(CIS_ROWS[0]) + '\r\n'
        self.source.write_bytes((duplicate * 2).encode('cp1252'))
        with self.assertRaises(sqlite3.IntegrityError):
            import_cis(self.source, self.database, snapshot_id='duplicate')
        self.assertEqual(self.database.read_bytes(), before)

    def test_cli_cis_import_does_not_create_working_model(self):
        completed = subprocess.run([sys.executable, '-m', 'drug_data_sync.bdpm', 'import-cis',
                                    str(self.source), str(self.database), '--snapshot', 'cli'],
                                   capture_output=True, text=True)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(json.loads(completed.stdout)['rows'], len(CIS_ROWS))
        self.assertEqual(self.query("SELECT name FROM sqlite_master WHERE name='bdpm_cis'"), [])


class BDPMLegacyMigrationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.database = self.root / 'legacy.sqlite'
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute('PRAGMA foreign_keys=ON')
            connection.execute('''CREATE TABLE bdpm_snapshot (
                id TEXT PRIMARY KEY NOT NULL, created_at TEXT NOT NULL, source_path TEXT NOT NULL,
                source_sha256 TEXT NOT NULL, encoding TEXT NOT NULL)''')
            connection.executemany('INSERT INTO bdpm_snapshot VALUES (?, ?, ?, ?, ?)',
                                   [('first', 'time1', 'path1', 'hash1', 'cp1252'),
                                    ('second', 'time2', 'path2', 'hash2', 'cp1252')])
            fields = ', '.join(f'{c}_raw TEXT NOT NULL' for c in RAW_COLUMNS)
            connection.execute(f'''CREATE TABLE bdpm_cis_compo_raw (
                id INTEGER PRIMARY KEY, snapshot_id TEXT NOT NULL REFERENCES bdpm_snapshot(id) ON DELETE CASCADE,
                source_line INTEGER NOT NULL CHECK(source_line>0), {fields}, UNIQUE(snapshot_id,source_line))''')
            connection.execute('''CREATE TABLE bdpm_compositions (
                id INTEGER PRIMARY KEY REFERENCES bdpm_cis_compo_raw(id) ON DELETE CASCADE,
                cis TEXT NOT NULL, substance_key TEXT NOT NULL, composition_type TEXT NOT NULL,
                component_number INTEGER NOT NULL)''')
            # IDs intentionally disagree with line, component, CIS and insertion order.
            for row_id, line, snapshot, fields in (
                (901, 2, 'first', ROWS[0]),
                (17, 1, 'first', (ROWS[1][0], ROWS[0][1], *ROWS[1][2:])),
                (400, 1, 'second', ROWS[2]),
            ):
                connection.execute('INSERT INTO bdpm_cis_compo_raw VALUES (' + ','.join('?' * 11) + ')',
                                   (row_id, snapshot, line, *fields))
                connection.execute('INSERT INTO bdpm_compositions VALUES (?, ?, ?, ?, ?)',
                                   (row_id, fields[0], ingredient_key(fields[3]), fields[6], int(fields[7])))
            connection.execute('CREATE INDEX bdpm_raw_snapshot_cis ON bdpm_cis_compo_raw(snapshot_id,cis_raw)')

    def query(self, sql):
        with closing(sqlite3.connect(self.database)) as connection:
            return connection.execute(sql).fetchall()

    def migrate(self):
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute('PRAGMA foreign_keys=ON')
            connection.execute('BEGIN')
            create_schema(connection)

    def test_atomic_migration_preserves_all_snapshots_ids_and_projection(self):
        old_fields = ', '.join(f'{c}_raw' for c in RAW_COLUMNS)
        before = self.query(f'SELECT id,snapshot_id,{old_fields} FROM bdpm_cis_compo_raw ORDER BY id')
        working = self.query('SELECT * FROM bdpm_compositions ORDER BY id')
        snapshots = self.query('SELECT * FROM bdpm_snapshot ORDER BY id')
        self.migrate()
        self.assertEqual(self.query(f'SELECT id,snapshot_id,{", ".join(RAW_COLUMNS)} '
                                    'FROM bdpm_cis_compo_raw ORDER BY id'), before)
        self.assertEqual(self.query('SELECT * FROM bdpm_compositions ORDER BY id'), working)
        self.assertEqual(self.query('SELECT * FROM bdpm_snapshot ORDER BY id'), snapshots)
        self.assertNotIn('source_line', [r[1] for r in self.query('PRAGMA table_info(bdpm_cis_compo_raw)')])
        self.assertEqual(self.query('SELECT snapshot_id,source_file,source_sha256 FROM bdpm_snapshot_source '
                                    'ORDER BY snapshot_id'),
                         [('first', 'CIS_COMPO_bdpm.txt', 'hash1'), ('second', 'CIS_COMPO_bdpm.txt', 'hash2')])
        self.assertEqual(self.query('PRAGMA foreign_key_check'), [])
        self.migrate()
        self.assertEqual(self.query('SELECT * FROM bdpm_compositions ORDER BY id'), working)

    def test_normalization_and_matching_use_opaque_ids_after_migration(self):
        from drug_data_sync.bdpm.matcher import BdpmCompositionMatcher

        normalize_snapshot(self.database, 'first')
        self.assertEqual({r[0] for r in self.query('SELECT id FROM bdpm_compositions')}, {901, 17, 400})
        result = BdpmCompositionMatcher(self.database, snapshot_id='first').match(['METFORMINE'])
        self.assertEqual(result.compatible_cis, ('00000001',))
        # Diagnostics are technical RAW references even when IDs bear no ordering meaning.
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("UPDATE bdpm_cis_compo_raw SET composition_type='XY' WHERE id=901")
        normalize_snapshot(self.database, 'first')
        result = BdpmCompositionMatcher(self.database, snapshot_id='first').match(['METFORMINE'])
        self.assertEqual(result.diagnostics[0].issues[0].raw_ids, (901,))

    def test_cis_import_migrates_legacy_without_changing_composition_working_rows(self):
        source = self.root / 'CIS_bdpm.txt'
        source.write_bytes(('\t'.join(CIS_ROWS[0]) + '\r\n').encode('cp1252'))
        working = self.query('SELECT * FROM bdpm_compositions ORDER BY id')
        import_cis(source, self.database, snapshot_id='first')
        self.assertEqual(self.query('SELECT * FROM bdpm_compositions ORDER BY id'), working)
        self.assertEqual(self.query("SELECT source_file FROM bdpm_snapshot_source WHERE snapshot_id='first' "
                                    'ORDER BY source_file'), [('CIS_COMPO_bdpm.txt',), ('CIS_bdpm.txt',)])
        self.assertEqual(self.query('PRAGMA foreign_key_check'), [])

    def test_migration_failure_restores_legacy_schema_raw_and_projection(self):
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute('''CREATE TRIGGER fail_restore BEFORE INSERT ON bdpm_compositions
                BEGIN SELECT RAISE(ABORT, 'controlled migration failure'); END''')
        before = self.database.read_bytes()
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'controlled migration failure'):
            self.migrate()
        self.assertEqual(self.database.read_bytes(), before)
        self.assertIn('source_line', [r[1] for r in self.query('PRAGMA table_info(bdpm_cis_compo_raw)')])

    def test_migration_handles_legacy_without_working_table(self):
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute('DROP TABLE bdpm_compositions')
        self.migrate()
        self.assertEqual(len(self.query('SELECT * FROM bdpm_cis_compo_raw')), 3)
        self.assertEqual(self.query('PRAGMA foreign_key_check'), [])


if __name__ == '__main__':
    unittest.main()
