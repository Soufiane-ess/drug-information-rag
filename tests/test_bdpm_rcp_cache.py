"""Persistent source-URL cache and progress, using temporary databases and mock HTTP."""

from contextlib import closing, redirect_stderr, redirect_stdout
from dataclasses import asdict, replace
import hashlib
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import httpx

from drug_data_sync.bdpm.__main__ import main
from drug_data_sync.bdpm.importer import import_cis
from drug_data_sync.bdpm.rcp_batch import run_rcp_batch
from drug_data_sync.bdpm.rcp_catalog import RcpDocumentCatalog
from drug_data_sync.bdpm.rcp_http import EmaHttpPolicy
from drug_data_sync.bdpm.rcp_ingestion import RcpDocumentIngester
from drug_data_sync.bdpm.rcp_normalization import BDPM_HTML_NORMALIZATION_VERSION
from drug_data_sync.bdpm.rcp_progress import RcpProgress
from drug_data_sync.bdpm.rcp_resolver import RcpReference, RcpResolver, bdpm_page_url
from test_bdpm_rcp_ingestion import EMA, HTML, NOW, PDF, resolved, response
from test_bdpm_rcp_http import FakeTime


class RcpCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.database = self.root / 'bdpm.sqlite'
        source = self.root / 'CIS_bdpm.txt'
        source.write_text(''.join(cis + '\t' * 11 + '\n' for cis in ('00000001', '00000002', '00000003')))
        for snapshot in ('first', 'second'):
            import_cis(source, self.database, snapshot_id=snapshot)
        self.catalog = RcpDocumentCatalog(self.database)
        self.requests = []
        self.time = FakeTime()
        self.policy = EmaHttpPolicy(minimum_interval=0, fallback_delay=0, jitter=lambda low, high: high,
            monotonic=self.time.monotonic, sleep=self.time.sleep, wall_clock=self.time.wall)

    def ingest(self, results=None, *, missing_only=False, handler=None, snapshot='first', progress=None):
        def capture(request):
            self.requests.append(str(request.url))
            return handler(request) if handler else response()
        with httpx.Client(transport=httpx.MockTransport(capture)) as client:
            return RcpDocumentIngester(client, self.catalog, snapshot_id=snapshot,
                clock=lambda: NOW, ema_policy=self.policy, missing_only=missing_only,
                progress=progress).ingest([resolved()] if results is None else results)

    def count(self, table):
        with closing(sqlite3.connect(self.database)) as connection:
            return connection.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]

    def damage_raw(self, sql):
        # Deliberately damaged fixtures only. Restore the exact trigger definition.
        action = 'delete' if sql.startswith('DELETE') else 'update'
        name = 'bdpm_rcp_document_raw_no_' + action
        with closing(sqlite3.connect(self.database)) as connection, connection:
            definition = connection.execute('SELECT sql FROM sqlite_master WHERE name=?', (name,)).fetchone()[0]
            connection.execute(f'DROP TRIGGER {name}')
            connection.execute(sql)
            connection.execute(definition)

    def test_valid_hit_reuses_id_without_http_or_duplicate_history(self):
        self.ingest()
        before = self.count('bdpm_rcp_acquisition')
        self.requests.clear()
        for _ in range(2):
            report = self.ingest(missing_only=True)
            self.assertEqual(report.outcomes[0].reused_acquisition_id, 1)
            self.assertTrue(report.outcomes[0].cache_hit)
            self.assertEqual(asdict(report.cache), {'hits': 1, 'misses': 0, 'downloads_avoided': 1})
            self.assertEqual(report.ema_http.requests, 0)
            self.assertEqual(report.validated_documents, ())
        self.assertEqual(self.requests, [])
        self.assertEqual(self.count('bdpm_rcp_acquisition'), before)
        self.assertEqual(self.count('bdpm_rcp_association'), 1)
        self.assertEqual(self.catalog.read(hashlib.sha256(PDF).hexdigest()), PDF)

    def test_miss_downloads_and_deduplicates_shared_url_then_attaches_new_cis(self):
        first = self.ingest([resolved(), resolved('00000002')], missing_only=True)
        self.assertEqual(asdict(first.cache), {'hits': 0, 'misses': 1, 'downloads_avoided': 0})
        self.assertEqual(self.requests, [EMA])
        self.requests.clear()
        for _ in range(2):
            report = self.ingest([resolved(), resolved('00000002'), resolved('00000003'), resolved('00000003')],
                                 missing_only=True)
            self.assertEqual(report.cache.hits, 1)
        self.assertEqual(self.requests, [])
        self.assertEqual(self.count('bdpm_rcp_association'), 3)
        self.assertEqual(self.count('bdpm_rcp_acquisition'), 1)
        self.assertEqual(len(self.catalog.for_cis('00000003', snapshot_id='first')), 1)

    def test_missing_only_deduplicates_identical_associations_on_initial_miss(self):
        for _ in range(2):
            self.ingest([resolved(), resolved()], missing_only=True)
        self.assertEqual(self.requests, [EMA])
        self.assertEqual(self.count('bdpm_rcp_acquisition'), 1)
        self.assertEqual(self.count('bdpm_rcp_association'), 1)

    def test_historical_429_is_miss_then_success_can_be_reused(self):
        failure = self.ingest(handler=lambda _: response(status=429))
        self.assertEqual(failure.ema_http.exhausted_acquisitions, 1)
        report = self.ingest(missing_only=True)
        self.assertEqual(report.cache.misses, 1)
        self.assertEqual(report.ema_http.requests, 1)
        hit = self.ingest(missing_only=True)
        self.assertEqual(hit.cache.hits, 1)
        self.assertEqual(self.count('bdpm_rcp_acquisition'), 2)

    def test_newest_valid_candidate_survives_later_failure(self):
        self.ingest()
        newer = PDF.replace(b'original', b'revised')
        self.ingest(handler=lambda _: response(newer))
        self.ingest(handler=lambda _: response(status=429))
        self.requests.clear()
        report = self.ingest(missing_only=True)
        self.assertEqual(report.outcomes[0].reused_acquisition_id, 2)
        self.assertEqual(report.outcomes[0].acquisition.sha256, hashlib.sha256(newer).hexdigest())
        self.assertEqual(self.requests, [])
        self.assertEqual(self.count('bdpm_rcp_acquisition'), 3)

    def test_without_flag_preserves_refresh_and_changed_versions(self):
        self.ingest()
        self.ingest()
        self.ingest(handler=lambda _: response(PDF.replace(b'original', b'updated')))
        self.assertEqual(len(self.requests), 3)
        self.assertEqual(self.count('bdpm_rcp_acquisition'), 3)
        self.assertEqual(self.count('bdpm_rcp_document_raw'), 2)

    def test_cache_is_scoped_to_selected_snapshot(self):
        self.ingest()
        report = self.ingest(missing_only=True, snapshot='second')
        self.assertEqual(report.cache.misses, 1)
        self.assertEqual(report.ema_http.requests, 1)
        self.assertEqual(self.count('bdpm_rcp_acquisition'), 2)
        self.assertEqual(len(self.catalog.for_cis('00000001', snapshot_id='first')), 1)
        self.assertEqual(len(self.catalog.for_cis('00000001', snapshot_id='second')), 1)
        report = self.ingest(missing_only=True, snapshot='second')
        self.assertEqual(report.outcomes[0].reused_acquisition_id, 2)
        with self.assertRaisesRegex(ValueError, 'selected snapshot'):
            self.catalog.associate_existing(1, snapshot_id='second', associations=report.outcomes[0].associations)

    def test_missing_raw_is_re_downloaded_and_restores_references(self):
        self.ingest()
        self.damage_raw('DELETE FROM bdpm_rcp_document_raw')
        self.requests.clear()
        report = self.ingest(missing_only=True)
        self.assertEqual(report.cache.misses, 1)
        self.assertEqual(self.requests, [EMA])
        self.assertEqual(self.catalog.read(hashlib.sha256(PDF).hexdigest()), PDF)
        with closing(sqlite3.connect(self.database)) as connection:
            self.assertEqual(connection.execute('PRAGMA foreign_key_check').fetchall(), [])

    def test_corrupt_raw_is_rejected_and_download_cannot_silently_reuse_bad_blob(self):
        self.ingest()
        self.damage_raw("UPDATE bdpm_rcp_document_raw SET content=x'01'")
        self.assertIsNone(self.catalog.reusable_acquisition(EMA, snapshot_id='first'))
        self.requests.clear()
        with self.assertRaisesRegex(ValueError, 'explicit repair'):
            self.ingest(missing_only=True)
        self.assertEqual(self.requests, [EMA])
        self.assertEqual(self.count('bdpm_rcp_acquisition'), 1)
        with self.assertRaisesRegex(ValueError, 'hash mismatch'):
            self.catalog.read(hashlib.sha256(PDF).hexdigest())

    def test_invalid_content_and_unknown_validation_are_not_reusable(self):
        first = self.ingest().outcomes[0]
        for changes, content in [({'normalized_sha256': None, 'normalization_version': None}, PDF),
                                 ({'normalization_error': 'invalid', 'normalized_sha256': None}, PDF),
                                 ({'normalized_sha256': 'incorrect'}, PDF),
                                 ({'normalization_version': 'unknown-contract'}, PDF),
                                 ({'sha256': hashlib.sha256(b'bad pdf').hexdigest(),
                                   'normalized_sha256': hashlib.sha256(b'bad pdf').hexdigest()}, b'bad pdf')]:
            with self.subTest(changes=changes):
                # Different URL isolates each invalid history from the initial valid URL.
                url = EMA.replace('example-', 'case-' + str(self.count('bdpm_rcp_acquisition')) + '-')
                acquisition = replace(first.acquisition, source_url=url, **changes)
                self.catalog.record('first', acquisition, first.associations, content)
                self.assertIsNone(self.catalog.reusable_acquisition(url, snapshot_id='first'))
                report = self.ingest([resolved(reference=RcpReference('EMA', 'PDF', url, 'fr'))], missing_only=True)
                self.assertEqual(report.cache.misses, 1)
                self.assertEqual(report.ema_http.requests, 1)

    def test_html_hit_uses_existing_normalization_and_preserves_fingerprint(self):
        html = resolved(reference=RcpReference('BDPM', 'HTML', bdpm_page_url('00000001'), None))
        initial = self.ingest([html], handler=lambda _: response(HTML, content_type='text/html'))
        report = self.ingest([html], missing_only=True)
        self.assertEqual(report.cache.hits, 1)
        self.assertEqual(report.bdpm_http.requests, 0)
        self.assertEqual(report.outcomes[0].acquisition.normalized_sha256,
                         initial.outcomes[0].acquisition.normalized_sha256)
        self.assertEqual(report.outcomes[0].acquisition.normalization_version, BDPM_HTML_NORMALIZATION_VERSION)

    def test_exact_source_url_is_key_not_response_url_or_content_hash(self):
        target = EMA.replace('example-', 'redirected-')
        self.ingest(handler=lambda request: response(status=302, headers={'Location': target})
                    if str(request.url) == EMA else response())
        self.assertIsNotNone(self.catalog.reusable_acquisition(EMA, snapshot_id='first'))
        self.assertIsNone(self.catalog.reusable_acquisition(target, snapshot_id='first'))
        report = self.ingest([resolved(), resolved('00000002', RcpReference('EMA', 'PDF', target, 'fr'))],
                             missing_only=True)
        self.assertEqual(report.cache.hits, 1)
        self.assertEqual(report.cache.misses, 1)
        self.assertEqual(self.count('bdpm_rcp_document_raw'), 1)

    def test_cache_does_not_bypass_reference_validation(self):
        self.ingest()
        invalid = replace(resolved(), source_page_url='https://untrusted.test')
        report = self.ingest([invalid], missing_only=True)
        self.assertEqual(report.cache.hits, 0)
        self.assertEqual(report.failures[0].acquisition.error_code, 'INVALID_REFERENCE')

    def test_index_is_non_unique_and_initialization_is_idempotent(self):
        self.ingest()
        self.catalog.initialize('first')
        with closing(sqlite3.connect(self.database)) as connection:
            indexes = connection.execute('PRAGMA index_list(bdpm_rcp_acquisition)').fetchall()
            self.assertTrue(any(row[1] == 'bdpm_rcp_acquisition_source_url' and not row[2] for row in indexes))
            self.assertEqual(connection.execute('PRAGMA integrity_check').fetchall(), [('ok',)])
        self.assertEqual(self.count('bdpm_rcp_acquisition'), 1)

    def test_existing_suitable_url_index_is_reused(self):
        self.catalog.initialize('first')
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute('DROP INDEX bdpm_rcp_acquisition_source_url')
            connection.execute('CREATE INDEX existing_url_index ON bdpm_rcp_acquisition(source_url, retrieved_at)')
        self.catalog.initialize('first')
        with closing(sqlite3.connect(self.database)) as connection:
            names = [row[1] for row in connection.execute('PRAGMA index_list(bdpm_rcp_acquisition)')]
        self.assertEqual(names, ['existing_url_index'])

    def test_batch_hit_metrics_keep_download_counters_and_local_coverage_separate(self):
        self.ingest()
        def handler(_):
            return response(f'<a href="{EMA}">RCP</a>'.encode(), content_type='text/html')
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            report = run_rcp_batch(resolver=RcpResolver(client), ingester=RcpDocumentIngester(
                client, self.catalog, snapshot_id='first', missing_only=True, ema_policy=self.policy), limit=2)
        stats = report.statistics
        self.assertEqual(stats.cache.hits, 1)
        self.assertEqual(stats.ingestion_attempts, 0)
        self.assertEqual(stats.successful_acquisitions, 0)
        self.assertEqual(stats.unique_documents_acquired_this_run, 0)
        self.assertEqual(stats.http_200_responses, 0)
        self.assertEqual(stats.validated_document_acquisitions, 0)
        self.assertEqual(stats.ema_http.requests, 0)
        self.assertEqual(stats.references_sharing_request, 1)
        self.assertEqual(stats.cis_with_validated_local_rcp, 2)
        self.assertEqual(stats.unique_stored_documents, 1)
        self.assertEqual(self.count('bdpm_rcp_association'), 2)

    def run_cli(self, *, missing_only=False, no_progress=False, status=200):
        output, errors = io.StringIO(), io.StringIO()
        def handler(request):
            return response(status=status) if request.url.host == 'www.ema.europa.eu' else response(
                f'<a href="{EMA}">RCP</a>'.encode(), content_type='text/html')
        options = ['--missing-only'] if missing_only else []
        if no_progress:
            options.append('--no-progress')
        args = ['bdpm', 'ingest-rcp', str(self.database), '--snapshot', 'first', '--limit', '2',
                '--ema-minimum-interval', '0', '--ema-fallback-delay', '0', *options]
        with closing(httpx.Client(transport=httpx.MockTransport(handler))) as client, \
                patch('drug_data_sync.bdpm.__main__.httpx.Client', return_value=client), \
                patch('sys.argv', args), redirect_stdout(output), redirect_stderr(errors):
            code = main()
        return code, json.loads(output.getvalue()), errors.getvalue()

    def test_cli_progress_to_stderr_preserves_json_and_cache_hit_counts(self):
        code, first, progress = self.run_cli(missing_only=True)
        self.assertEqual(code, 0)
        self.assertEqual(first['statistics']['cache']['misses'], 1)
        self.assertIn('RCP ingestion: 2/2 (100%)', progress)
        self.assertIn('Downloaded: 1', progress)
        code, cached, progress = self.run_cli(missing_only=True)
        self.assertEqual(cached['statistics']['cache'], {'hits': 1, 'misses': 0, 'downloads_avoided': 1})
        self.assertIn('Cache hits: 1', progress)
        self.assertIn('Downloaded: 0', progress)
        self.assertNotIn('\x1b', progress)
        self.assertNotIn('\r', progress)
        self.assertEqual(self.count('bdpm_rcp_acquisition'), 1)

    def test_cli_no_progress_and_default_refresh(self):
        self.run_cli(missing_only=True)
        code, report, errors = self.run_cli(no_progress=True)
        self.assertEqual(code, 0)
        self.assertEqual(errors, '')
        self.assertEqual(report['statistics']['cache']['hits'], 0)
        self.assertEqual(report['statistics']['successful_acquisitions'], 1)
        self.assertEqual(self.count('bdpm_rcp_acquisition'), 2)

    def test_cli_failure_completes_progress_and_can_recover(self):
        code, failed, progress = self.run_cli(missing_only=True, status=429)
        self.assertEqual(code, 1)
        self.assertEqual(failed['statistics']['cache']['misses'], 1)
        self.assertEqual(failed['statistics']['ema_http']['requests'], 3)
        self.assertIn('RCP ingestion: 2/2 (100%)', progress)
        self.assertIn('Failed: 1', progress)
        code, recovered, _ = self.run_cli(missing_only=True)
        self.assertEqual(code, 0)
        self.assertEqual(recovered['statistics']['cache']['misses'], 1)
        self.assertEqual(recovered['statistics']['successful_acquisitions'], 1)

    def test_progress_counts_cis_only_after_all_urls_finish_and_ignores_duplicates(self):
        output = io.StringIO()
        progress = RcpProgress(output, monotonic=self.time.monotonic)
        second_url = EMA.replace('example-', 'other-')
        item = replace(resolved(), references=(resolved().references[0],
                       RcpReference('EMA', 'PDF', second_url, 'fr')))
        progress.start(3)
        for _ in range(3):
            progress.resolution_completed()
        progress.acquiring([item, resolved('00000002'), replace(resolved('00000003'), references=())])
        self.assertEqual(progress.completed, 1)
        progress.document_completed(EMA, cache_hit=True, failed=False)
        self.assertEqual(progress.completed, 2)
        progress.document_completed(EMA, cache_hit=True, failed=False)
        self.assertEqual(progress.cache_hits, 1)
        progress.document_completed(second_url, cache_hit=False, failed=True)
        self.assertEqual(progress.completed, 3)
        self.assertEqual(progress.failed, 1)
        self.assertIn('3/3 (100%)', output.getvalue())

    def test_retry_wait_is_visible_without_advancing_cis(self):
        output = io.StringIO()
        progress = RcpProgress(output, monotonic=self.time.monotonic)
        self.policy.minimum_interval = 5
        self.policy.fallback_delay = 60
        def handler(_):
            return response(status=429) if len(self.requests) == 1 else response()
        result = self.ingest(missing_only=True, handler=handler, progress=progress)
        self.assertEqual(progress.completed, 1)
        self.assertEqual(progress.downloaded, 1)
        self.assertEqual(result.ema_http.requests, 2)
        self.assertIn('EMA HTTP 429 cooldown: waiting 60.0s', output.getvalue())
        self.assertIn('0/1 (0%)', output.getvalue())
        self.assertIn('1/1 (100%)', output.getvalue())
        self.assertEqual(self.time.waits, [60])

    def test_redirected_progress_is_rate_limited_between_percentage_updates(self):
        output = io.StringIO()
        progress = RcpProgress(output, monotonic=self.time.monotonic)
        progress.start(1000)
        for seconds in range(1, 10):
            self.time.now = seconds
            progress.status('downloading', force=False)
        self.assertEqual(len(output.getvalue().splitlines()), 1)
        self.time.now = 10
        progress.status('downloading', force=False)
        self.assertEqual(len(output.getvalue().splitlines()), 2)

    def test_no_reference_and_empty_populations_complete_without_downloads(self):
        for results, total in [([], 0), ([replace(resolved(), references=())], 1)]:
            progress = RcpProgress(io.StringIO())
            self.ingest(results, missing_only=True, progress=progress)
            self.assertEqual(progress.completed, total)
        self.assertEqual(self.requests, [])
