"""Offline checks for the source-specific AMMPS commands."""

from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from drug_data_sync.ammps.__main__ import main
from drug_data_sync.ammps.downloader import SnapshotError, USER_AGENT


class AMMPSCLITests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)

    def run_command(self, *args):
        return subprocess.run(
            [sys.executable, '-m', 'drug_data_sync.ammps', *map(str, args)],
            cwd=Path(__file__).resolve().parents[1], capture_output=True,
            text=True, timeout=30,
        )

    def test_help_and_command_help(self):
        for args, expected in [(('--help',), 'download'),
                               (('download', '--help'), '--resume'),
                               (('normalize-forms-presentations', '--help'), '--snapshot'),
                               (('link-generics', '--help'), '--snapshot'),
                               (('normalize-generic-groups', '--help'), '--snapshot'),
                               (('import', '--help'), 'snapshot_path')]:
            with self.subTest(args=args):
                result = self.run_command(*args)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(expected, result.stdout)

    def test_missing_arguments(self):
        for args in [(), ('import',)]:
            result = self.run_command(*args)
            self.assertEqual(result.returncode, 2)
            self.assertIn('usage:', result.stderr)

    def test_download_arguments_and_http_settings(self):
        snapshot = self.root / 'snapshot'
        snapshot.mkdir()
        (snapshot / 'manifest.json').write_text('{"status": "partial"}')
        with patch('sys.argv', ['ammps', 'download', '--root', str(self.root),
                                '--resume', str(snapshot), '--page-limit', '3']), \
                patch('drug_data_sync.ammps.__main__.httpx.Client') as client, \
                patch('drug_data_sync.ammps.__main__.SnapshotDownloader') as downloader:
            downloader.return_value.acquire.return_value = snapshot
            self.assertEqual(main(), 0)
            downloader.assert_called_once_with(client.return_value.__enter__.return_value)
            downloader.return_value.acquire.assert_called_once_with(
                self.root, resume=snapshot, page_limit=3)
            kwargs = client.call_args.kwargs
            self.assertEqual(kwargs['headers'], {'User-Agent': USER_AGENT})
            self.assertEqual(kwargs['timeout'], 30.0)
            self.assertFalse(kwargs['follow_redirects'])
            self.assertEqual(kwargs['limits'].max_keepalive_connections, 0)

    def test_download_defaults_and_failure(self):
        with patch('sys.argv', ['ammps', 'download']), \
                patch('drug_data_sync.ammps.__main__.httpx.Client'), \
                patch('drug_data_sync.ammps.__main__.SnapshotDownloader') as downloader:
            downloader.return_value.acquire.side_effect = SnapshotError('controlled failure')
            with self.assertLogs('drug_data_sync.ammps.__main__', level='ERROR'):
                self.assertEqual(main(), 1)
            downloader.return_value.acquire.assert_called_once_with(
                Path('raw_data/ammps/snapshots'), resume=None, page_limit=None)
            downloader.return_value.acquire.side_effect = KeyboardInterrupt
            with self.assertLogs('drug_data_sync.ammps.__main__', level='ERROR'):
                self.assertEqual(main(), 130)

    def test_invalid_limit_never_opens_http_client(self):
        for limit in ['0', '-1']:
            with patch('sys.argv', ['ammps', 'download', '--page-limit', limit]), \
                    patch('drug_data_sync.ammps.__main__.httpx.Client') as client, \
                    patch('sys.stderr'), self.assertRaises(SystemExit) as error:
                main()
            self.assertEqual(error.exception.code, 2)
            client.assert_not_called()

    def test_import_local_snapshot_and_rerun(self):
        snapshot = self.root / 'snapshot'
        snapshot.mkdir()
        manifest = {'version': 2, 'status': 'complete', 'snapshot_id': 'fixture',
                    'created_at': '2026-10-26T15:38:50Z', 'sources': {}}
        fixtures = Path(__file__).parent / 'fixtures' / 'ammps'
        for source in ['medicines', 'generics', 'withdrawn']:
            body = (fixtures / f'{source}.html').read_bytes()
            (snapshot / source).mkdir()
            (snapshot / source / 'page-0001.html').write_bytes(body)
            manifest['sources'][source] = {
                'url': 'https://www.ammps.gov.ma/source', 'status': 'complete',
                'expected_page_count': 1, 'downloaded_page_count': 1,
                'reported_total_count': 2 if source == 'generics' else 1,
                'missing_page_ranges': [], 'failed_pages': {},
                'pages': {'1': {'encoding': 'utf-8', 'size_bytes': len(body),
                                 'sha256': hashlib.sha256(body).hexdigest()}}}
        (snapshot / 'manifest.json').write_text(json.dumps(manifest))
        database = self.root / 'output' / 'ammps.sqlite'
        reports = []
        for _ in range(2):
            result = self.run_command('import', snapshot, database)
            self.assertEqual(result.returncode, 0, result.stderr)
            reports.append(json.loads(result.stdout))
        self.assertEqual(reports[0], reports[1])
        self.assertEqual(reports[0]['tables']['ammps_drug']['rows'], 1)
        self.assertEqual(reports[0]['foreign_key_violations'], [])
        with closing(sqlite3.connect(database)) as connection:
            self.assertEqual(connection.execute('SELECT COUNT(*) FROM ammps_snapshot').fetchone()[0], 1)

        result = self.run_command('normalize-ingredients', database, '--snapshot', 'fixture')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['parsed'], 1)

        with closing(sqlite3.connect(database)) as connection:
            before_ingredients = connection.execute('SELECT * FROM ammps_active_ingredient_normalized').fetchall()
        result = self.run_command('normalize-forms-presentations', database, '--snapshot', 'fixture')
        self.assertEqual(result.returncode, 0, result.stderr)
        # The fixture's "FLACON MONO DOSE" is outside the reviewed container vocabulary.
        self.assertEqual(json.loads(result.stdout)['unresolved'], 1)
        with closing(sqlite3.connect(database)) as connection:
            self.assertEqual(connection.execute('SELECT * FROM ammps_active_ingredient_normalized').fetchall(),before_ingredients)
            self.assertEqual(connection.execute('SELECT form_key,form_normalized FROM ammps_drug_form_normalized').fetchall(),
                             [('SOLUTION INJECTABLE',None)])
            self.assertEqual(connection.execute('SELECT volume_value,volume_unit FROM ammps_drug_presentation_normalized').fetchall(),
                             [(None,None)])
        with closing(sqlite3.connect(database)) as connection:
            self.assertEqual(connection.execute('''SELECT strength_value, strength_unit,
                strength_basis_value, strength_basis_unit FROM ammps_active_ingredient_normalized''').fetchall(),
                [('250', 'MBQ', '1', 'ML')])
        result = self.run_command('link-generics', database, '--snapshot', 'fixture')
        self.assertEqual(result.returncode, 0, result.stderr)
        member_count = reports[0]['tables']['ammps_generic_drug']['rows']
        self.assertEqual(json.loads(result.stdout)['members'], member_count)
        with closing(sqlite3.connect(database)) as connection:
            self.assertEqual(connection.execute('SELECT COUNT(*) FROM ammps_generic_drug_link').fetchone()[0],member_count)
            self.assertEqual(connection.execute('PRAGMA foreign_key_check').fetchall(),[])
            before_links = connection.execute('SELECT * FROM ammps_generic_drug_link ORDER BY ammps_generic_drug_id').fetchall()
        result = self.run_command('normalize-generic-groups', database, '--snapshot', 'fixture')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['groups'], reports[0]['tables']['ammps_generic_group']['rows'])
        with closing(sqlite3.connect(database)) as connection:
            self.assertEqual(connection.execute('SELECT * FROM ammps_generic_drug_link ORDER BY ammps_generic_drug_id').fetchall(),before_links)
        # Raw re-import can replace source rows; its cascade clears stale projections.
        result = self.run_command('import', snapshot, database)
        self.assertEqual(result.returncode, 0, result.stderr)
        with closing(sqlite3.connect(database)) as connection:
            self.assertEqual(connection.execute('SELECT COUNT(*) FROM ammps_active_ingredient_normalized').fetchone()[0], 0)
            for table in ('ammps_drug_form_normalized','ammps_drug_presentation_normalized','ammps_generic_drug_link',
                          'ammps_generic_group_normalized','ammps_generic_group_ingredient_normalized'):
                self.assertEqual(connection.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0],0)
        result = self.run_command('normalize-ingredients', database, '--snapshot', 'fixture')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['parsed'], 1)

    def test_import_missing_snapshot_fails(self):
        database = self.root / 'ammps.sqlite'
        result = self.run_command('import', self.root / 'missing', database)
        self.assertEqual(result.returncode, 1)
        self.assertIn('Import failed:', result.stderr)
        self.assertFalse(database.exists())


if __name__ == '__main__':
    unittest.main()
