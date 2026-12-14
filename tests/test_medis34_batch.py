"""Batch orchestration only: no real corpus extraction."""
import argparse
from contextlib import redirect_stderr
from concurrent.futures import ThreadPoolExecutor
import hashlib
import io
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from threading import Barrier, Lock
import unittest
from unittest.mock import patch

from scripts.extract_rcp import batch, ema_inventory, html_inventory, html_process, batch_results
from tests.test_bdpm_rcp_sections import html


class BatchTests(unittest.TestCase):
    def test_parallel_jobs_bounded_to_three_and_errors_isolated(self):
        barrier = Barrier(3, timeout=10)
        lock = Lock()
        active = peak = 0
        def task(catalog, root, record, captures, ema_root, ema_options):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            barrier.wait()
            with lock:
                active -= 1
            return dict(phase='execution_error' if record['cis']=='2' else 'completed')
        records = [(i, dict(raw_sha256=str(i), cis=str(i), source='ema' if i % 2 == 0 else 'html')) for i in range(6)]
        with patch('scripts.extract_rcp.ProcessPoolExecutor',
                   side_effect=lambda max_workers, mp_context: ThreadPoolExecutor(max_workers=max_workers)), \
                patch('scripts.extract_rcp.batch_task', side_effect=task):
            results = list(batch_results(records, Path('catalog'), Path('root'), 1, 3, Path('ema'), {}))
        self.assertEqual(peak, 3)
        self.assertEqual({i for i, _, _ in results}, set(range(6)))
        self.assertEqual(sum(r['phase']=='execution_error' for _, _, r in results), 1)

    def test_spawned_pool_extracts_and_resumes_both_formats(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            catalog = root/'catalog.sqlite'
            with sqlite3.connect(catalog) as db:
                db.executescript('''CREATE TABLE bdpm_rcp_document_raw(sha256 TEXT,content BLOB);
                    CREATE TABLE bdpm_rcp_acquisition(id INTEGER,snapshot_id TEXT,source_url TEXT,sha256 TEXT);
                    CREATE TABLE bdpm_rcp_association(acquisition_id INTEGER,cis TEXT,source TEXT,document_type TEXT);
                    CREATE TABLE bdpm_cis_raw(snapshot_id TEXT,cis TEXT,authorization_status TEXT,
                        commercialization_status TEXT,availability_status TEXT);''')
                for i in range(3):
                    cis = str(60000001+i)
                    raw = html({'4.5':f'<p>Interactions document {i}.</p>'})
                    sha = hashlib.sha256(raw).hexdigest()
                    db.execute('INSERT INTO bdpm_rcp_document_raw VALUES (?,?)', (sha,raw))
                    db.execute('INSERT INTO bdpm_rcp_acquisition VALUES (?,?,?,?)',
                        (i,'s','https://base-donnees-publique.medicaments.gouv.fr/medicament/'+cis+'/extrait',sha))
                    db.execute('INSERT INTO bdpm_rcp_association VALUES (?,?,?,?)', (i,cis,'BDPM','HTML'))
                    db.execute('INSERT INTO bdpm_cis_raw VALUES (?,?,?,?,?)', ('s',cis,'Autorisé','Commercialisé','Disponible'))
                import pymupdf
                with pymupdf.open() as pdf:
                    pdf.new_page().insert_text((50, 80), 'Document EMA de test.')
                    pdf_raw = pdf.tobytes()
                pdf_sha = hashlib.sha256(pdf_raw).hexdigest()
                db.execute('INSERT INTO bdpm_rcp_document_raw VALUES (?,?)', (pdf_sha, pdf_raw))
                db.execute('INSERT INTO bdpm_rcp_acquisition VALUES (?,?,?,?)',
                           (4, 's', 'https://ema.europa.eu/test.pdf', pdf_sha))
                db.executemany('INSERT INTO bdpm_rcp_association VALUES (?,?,?,?)',
                               [(4, '60000001', 'EMA', 'PDF'), (4, '60000002', 'EMA', 'PDF')])
            before = catalog.read_bytes()
            command = [sys.executable, '-m', 'scripts.extract_rcp',
                '--output', str(root/'output'), 'batch', '--catalog', str(catalog),
                '--source', 'all', '--workers', '3', '--captures', '1']
            completed = subprocess.run(command, capture_output=True, text=True, timeout=60)
            self.assertEqual(completed.returncode, 0, completed.stderr)
            first = json.loads(completed.stdout)
            self.assertEqual(first['processed'], 4)
            self.assertIn('[4/4]', completed.stderr)
            self.assertTrue(all(r['phase']=='completed' for r in first['results']), first)
            resumed = subprocess.run(command, capture_output=True, text=True, timeout=60)
            self.assertEqual(resumed.returncode, 0, resumed.stderr)
            results = json.loads(resumed.stdout)['results']
            self.assertTrue(all(r['reused'] for r in results if r['source']=='html'))
            ema = [r for r in results if r['source']=='ema']
            self.assertEqual(len(ema), 1)
            self.assertEqual(ema[0]['attempts'], 1)
            self.assertEqual(len(ema[0]['results']), 2)
            self.assertEqual(catalog.read_bytes(), before)

    def test_html_resume_integrity_and_error_receipt(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            record = dict(raw_sha256='a'*64, cis='60000001')
            with patch('scripts.extract_rcp.RcpDocumentCatalog'), \
                    patch('scripts.extract_rcp.source_context', return_value=('url', [], {})), \
                    patch('scripts.extract_rcp.SectionStore') as store:
                folder = root/'html'/record['raw_sha256']/record['cis']/'extractions'
                def extract(*args, **kwargs):
                    folder.mkdir(parents=True)
                    (folder/'document.json').write_text('{}')
                    return dict(validated=True)
                store.return_value.process.side_effect = extract
                self.assertFalse(html_process(root/'catalog', root, record, 1)['reused'])
                self.assertTrue(html_process(root/'catalog', root, record, 1)['reused'])
                self.assertEqual(store.return_value.process.call_count, 1)
                (folder/'document.json').write_text('{"altered":true}')
                with self.assertRaisesRegex(ValueError, 'integrity'):
                    html_process(root/'catalog', root, record, 1)
                self.assertEqual(store.return_value.process.call_count, 1)
                record['cis'] = '60000002'
                store.return_value.process.side_effect = ValueError('deterministic')
                self.assertEqual(html_process(root/'catalog', root, record, 1)['phase'], 'execution_error')
                self.assertTrue(html_process(root/'catalog', root, record, 1)['reused'])
                self.assertEqual(store.return_value.process.call_count, 2)

    def test_combined_dispatch_preserves_both_sources(self):
        with tempfile.TemporaryDirectory() as directory:
            args = argparse.Namespace(workers=1, output=Path(directory), catalog=Path('catalog'),
                source='all', captures=1, retry_transient=False, max_attempts=3, timeout=600)
            with patch('scripts.extract_rcp.ema_inventory', return_value=['ema']), \
                    patch('scripts.extract_rcp.html_inventory', return_value=[dict(raw_sha256='html',cis='60000001')]), \
                    patch('scripts.extract_rcp.EmaSectionStore') as ema, \
                    patch('scripts.extract_rcp.html_process', return_value=dict(phase='completed', results=[])) as html, \
                    redirect_stderr(io.StringIO()):
                ema.return_value.process.return_value = dict(phase='completed', attempts=[], results=[])
                report = batch(args)
                self.assertEqual([r['source'] for r in report['results']], ['ema','html'])
                ema.assert_called_once_with(args.output/'ema'/'ema')
                html.assert_called_once()

    def test_distinct_ema_inventory_read_only(self):
        with tempfile.TemporaryDirectory() as directory:
            catalog = Path(directory)/'catalog.sqlite'
            with sqlite3.connect(catalog) as db:
                db.executescript('''CREATE TABLE bdpm_rcp_acquisition(id INTEGER, sha256 TEXT);
                    CREATE TABLE bdpm_rcp_association(acquisition_id INTEGER,cis TEXT,source TEXT,document_type TEXT);
                    INSERT INTO bdpm_rcp_acquisition VALUES(1,'b'),(2,'a'),(3,'html');
                    INSERT INTO bdpm_rcp_association VALUES(1,'1','EMA','PDF'),(1,'2','EMA','PDF'),
                    (2,'3','EMA','PDF'),(3,'4','BDPM','HTML'),(3,'4','BDPM','HTML');''')
            before = catalog.read_bytes()
            self.assertEqual(ema_inventory(catalog), ['a', 'b'])
            self.assertEqual(html_inventory(catalog), [dict(raw_sha256='html',cis='4')])
            self.assertEqual(catalog.read_bytes(), before)

    def test_continuation_resume_options_and_separate_reports(self):
        with tempfile.TemporaryDirectory() as directory:
            args = argparse.Namespace(workers=1, output=Path(directory), catalog=Path(directory)/'catalog',
                                      retry_transient=True, max_attempts=4, timeout=100)
            completed = dict(phase='completed', attempts=[{}], results=[dict(technically_validated=False)])
            with patch('scripts.extract_rcp.ema_inventory', return_value=['a','b','c']), \
                    patch('scripts.extract_rcp.EmaSectionStore') as store, redirect_stderr(io.StringIO()) as log:
                store.return_value.process.side_effect = [ValueError('integrity'),
                    dict(phase='transient_error', attempts=[{}]), completed, completed, completed, completed]
                first = batch(args)
                second = batch(args)
                self.assertEqual(first['phases'], dict(execution_error=1, transient_error=1, completed=1))
                self.assertEqual(second['remaining'], 0)
                self.assertIn('[3/3]', log.getvalue())
                store.return_value.process.assert_any_call(args.catalog, 'b', retry_transient=True,
                                                          max_attempts=4, timeout=100)
            reports = list((args.output/'batch-reports').glob('*.json'))
            self.assertEqual(len(reports), 2)
            self.assertTrue(all(json.loads(p.read_text())['processed']==3 for p in reports))

    def test_interruption_saves_partial_report(self):
        with tempfile.TemporaryDirectory() as directory:
            args = argparse.Namespace(workers=1, output=Path(directory), catalog=Path('catalog'),
                                      retry_transient=False, max_attempts=3, timeout=600)
            with patch('scripts.extract_rcp.ema_inventory', return_value=['a','b']), \
                    patch('scripts.extract_rcp.EmaSectionStore') as store, redirect_stderr(io.StringIO()):
                store.return_value.process.side_effect = [dict(phase='completed', attempts=[], results=[]), KeyboardInterrupt]
                with self.assertRaises(KeyboardInterrupt):
                    batch(args)
            report = json.loads(next((args.output/'batch-reports').glob('*.json')).read_text())
            self.assertTrue(report['interrupted'])
            self.assertEqual(report['remaining'], 1)


if __name__ == '__main__':
    unittest.main()
