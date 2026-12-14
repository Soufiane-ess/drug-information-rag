"""RCP reset exercises temporary databases exclusively."""

from contextlib import closing, redirect_stdout
import hashlib
import io
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from drug_data_sync.bdpm.__main__ import main
from drug_data_sync.bdpm.importer import import_cis
from drug_data_sync.bdpm.rcp_catalog import RcpAcquisition, RcpAssociation, RcpDocumentCatalog
from drug_data_sync.bdpm.rcp_maintenance import RCP_TABLES, reset_rcp


class RcpMaintenanceTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.database = self.root / 'bdpm.sqlite'
        self.backup = self.root / 'backup.sqlite'
        source = self.root / 'CIS_bdpm.txt'
        source.write_bytes(('00000001\t' + '\t'.join([''] * 11) + '\r\n').encode('cp1252'))
        import_cis(source, self.database, snapshot_id='first')
        catalog = RcpDocumentCatalog(self.database)
        catalog.initialize('first')
        content = b'original bytes'
        catalog.record('first', RcpAcquisition('https://example.test/rcp', None, '2026-11-09',
            'text/html', hashlib.sha256(content).hexdigest(), 200, None, None),
            (RcpAssociation('00000001', 'https://example.test', 'BDPM', 'HTML', None,
                            'AVAILABLE', 'OFFICIAL_DOCUMENT_REFERENCES'),), content)
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute('CREATE INDEX acquisition_url ON bdpm_rcp_acquisition(source_url)')

    def dump(self, database: Path) -> str:
        with closing(sqlite3.connect(database)) as connection:
            return '\n'.join(connection.iterdump())

    def test_reset_preserves_backup_schema_unrelated_rows_and_protections(self) -> None:
        before = self.dump(self.database)
        with closing(sqlite3.connect(self.database)) as connection:
            schema = connection.execute('SELECT * FROM sqlite_master ORDER BY name').fetchall()
            unrelated = {name: connection.execute(f'SELECT * FROM "{name}"').fetchall()
                         for (name,) in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
                         if name not in RCP_TABLES}
        self.assertEqual(reset_rcp(self.database, self.backup, confirmed=True), dict.fromkeys(RCP_TABLES, 1))
        self.assertEqual(self.dump(self.backup), before)
        with closing(sqlite3.connect(self.database)) as connection:
            # Root pages may be reassigned when restoring triggers; compare SQL schema objects.
            after = connection.execute('SELECT * FROM sqlite_master ORDER BY name').fetchall()
            self.assertEqual([row[:3] + row[4:] for row in after], [row[:3] + row[4:] for row in schema])
            for table in RCP_TABLES:
                self.assertEqual(connection.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0], 0)
            for name, rows in unrelated.items():
                self.assertEqual(connection.execute(f'SELECT * FROM "{name}"').fetchall(), rows)
            self.assertEqual(connection.execute('PRAGMA foreign_key_check').fetchall(), [])
            self.assertEqual(connection.execute('PRAGMA integrity_check').fetchall(), [('ok',)])
        # Refill from the backup and exercise all six restored immutability triggers.
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute('PRAGMA foreign_keys=ON')
            connection.execute('ATTACH DATABASE ? AS saved', (str(self.backup),))
            for table in reversed(RCP_TABLES):
                connection.execute(f'INSERT INTO main.{table} SELECT * FROM saved.{table}')
        for table in RCP_TABLES:
            for sql in (f'DELETE FROM {table}', f'UPDATE {table} SET rowid=rowid'):
                with closing(sqlite3.connect(self.database)) as connection, self.assertRaisesRegex(
                        sqlite3.IntegrityError, 'immutable'):
                    connection.execute(sql)

    def test_failure_after_deletes_rolls_back_rows_and_triggers(self) -> None:
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute('CREATE TABLE unrelated_bad_fk (id TEXT REFERENCES bdpm_snapshot(id))')
            connection.execute("INSERT INTO unrelated_bad_fk VALUES ('missing')")
        before = self.dump(self.database)
        with self.assertRaisesRegex(ValueError, 'Foreign key check failed'):
            reset_rcp(self.database, self.backup, confirmed=True)
        self.assertEqual(self.dump(self.database), before)
        self.assertEqual(self.dump(self.backup), before)

    def test_confirmation_and_existing_backup_refused_without_changes(self) -> None:
        before = self.dump(self.database)
        with self.assertRaisesRegex(ValueError, 'confirmation|confirm'):
            reset_rcp(self.database, self.backup)
        self.assertFalse(self.backup.exists())
        self.backup.write_bytes(b'keep this')
        with self.assertRaises(FileExistsError):
            reset_rcp(self.database, self.backup, confirmed=True)
        self.assertEqual(self.backup.read_bytes(), b'keep this')
        self.assertEqual(self.dump(self.database), before)

    def test_backup_failure_leaves_database_untouched(self) -> None:
        before = self.dump(self.database)
        with self.assertRaises(OSError):
            reset_rcp(self.database, self.root / 'missing' / 'backup.sqlite', confirmed=True)
        self.assertEqual(self.dump(self.database), before)

    def test_unrelated_inbound_foreign_key_is_refused(self) -> None:
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute('CREATE TABLE extra (acquisition INTEGER REFERENCES bdpm_rcp_acquisition(id) ON DELETE CASCADE)')
            connection.execute('INSERT INTO extra VALUES (1)')
        before = self.dump(self.database)
        with self.assertRaisesRegex(ValueError, 'Unrelated table'):
            reset_rcp(self.database, self.backup, confirmed=True)
        self.assertEqual(self.dump(self.database), before)

    def test_missing_database_is_not_created(self) -> None:
        missing = self.root / 'absent.sqlite'
        with self.assertRaises(sqlite3.OperationalError):
            reset_rcp(missing, self.backup, confirmed=True)
        self.assertFalse(missing.exists())
        self.assertFalse(self.backup.exists())

    def test_cli_requires_confirmation_and_reports_checks(self) -> None:
        args = ['bdpm', 'reset-rcp', str(self.database), '--backup', str(self.backup)]
        before = self.dump(self.database)
        with patch('sys.argv', args), patch('sys.stderr', new_callable=io.StringIO), self.assertRaises(SystemExit):
            main()
        self.assertEqual(self.dump(self.database), before)
        output = io.StringIO()
        with patch('sys.argv', args + ['--confirm-reset-rcp']), redirect_stdout(output):
            self.assertEqual(main(), 0)
        self.assertIn('"integrity_check": "ok"', output.getvalue())

    def test_custom_trigger_is_restored_without_unrelated_side_effects(self) -> None:
        definition = ('CREATE TRIGGER custom_delete AFTER DELETE ON bdpm_rcp_document_raw '
                      'BEGIN INSERT INTO unrelated_log VALUES (old.sha256); END')
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute('CREATE TABLE unrelated_log (hash TEXT)')
            connection.execute(definition)
        reset_rcp(self.database, self.backup, confirmed=True)
        with closing(sqlite3.connect(self.database)) as connection:
            self.assertEqual(connection.execute('SELECT * FROM unrelated_log').fetchall(), [])
            self.assertEqual(connection.execute(
                "SELECT sql FROM sqlite_master WHERE name='custom_delete'").fetchone()[0], definition)

    def test_missing_rcp_tables_are_not_created(self) -> None:
        database = self.root / 'uninitialized.sqlite'
        with closing(sqlite3.connect(database)) as connection:
            connection.execute('CREATE TABLE unrelated (id INTEGER)')
        before = self.dump(database)
        with self.assertRaisesRegex(ValueError, 'All three RCP tables'):
            reset_rcp(database, self.backup, confirmed=True)
        self.assertEqual(self.dump(database), before)
        self.assertFalse(self.backup.exists())

    def test_wal_backup_contains_committed_rows(self) -> None:
        with closing(sqlite3.connect(self.database)) as writer:
            writer.execute('PRAGMA journal_mode=WAL')
            writer.execute("INSERT INTO bdpm_rcp_document_raw VALUES ('wal', x'01')")
            writer.commit()
            before = self.dump(self.database)
            reset_rcp(self.database, self.backup, confirmed=True)
        self.assertEqual(self.dump(self.backup), before)
