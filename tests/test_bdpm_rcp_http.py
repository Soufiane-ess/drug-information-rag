"""Offline EMA pacing/retries and independent acquisition flows; no real sleeps."""

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import timedelta
from email.utils import format_datetime
from pathlib import Path
import sqlite3
import tempfile
from threading import Barrier, Event, Lock
import unittest
from unittest.mock import patch

import httpx

from drug_data_sync.bdpm.importer import import_cis
from drug_data_sync.bdpm.rcp_batch import run_rcp_batch
from drug_data_sync.bdpm.rcp_catalog import RcpDocumentCatalog
from drug_data_sync.bdpm.rcp_http import EmaHttpPolicy
from drug_data_sync.bdpm.rcp_ingestion import RcpDocumentIngester, RcpIngestionResult
from drug_data_sync.bdpm.rcp_resolver import RcpReference, RcpResolutionResult, RcpResolver, bdpm_page_url
from test_bdpm_rcp_ingestion import EMA, HTML, NOW, PDF, resolved, response


class FakeTime:
    def __init__(self) -> None:
        self.now = 0.0
        self.waits: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.waits.append(seconds)
        self.now += seconds

    def wall(self):
        return NOW + timedelta(seconds=self.now)


class RcpHttpTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        source = root / 'CIS_bdpm.txt'
        source.write_text(''.join(cis + '\t' * 11 + '\n' for cis in ('00000001', '00000002')))
        self.database = root / 'bdpm.sqlite'
        import_cis(source, self.database, snapshot_id='first')
        self.catalog = RcpDocumentCatalog(self.database)
        self.time = FakeTime()
        self.policy = EmaHttpPolicy(minimum_interval=5, max_backoff=60, jitter=lambda low, high: high,
                                    monotonic=self.time.monotonic, sleep=self.time.sleep,
                                    wall_clock=self.time.wall)
        self.starts: list[float] = []
        self.html = resolved('00000002', RcpReference('BDPM', 'HTML', bdpm_page_url('00000002'), None))

    def ingest(self, handler: Callable[[httpx.Request], httpx.Response],
               results: list[RcpResolutionResult] | None = None) -> RcpIngestionResult:
        def capture(request: httpx.Request) -> httpx.Response:
            if request.url.host == 'www.ema.europa.eu':
                self.starts.append(self.time.now)
            return handler(request)
        with httpx.Client(transport=httpx.MockTransport(capture)) as client:
            return RcpDocumentIngester(client, self.catalog, snapshot_id='first', clock=lambda: NOW,
                                       ema_policy=self.policy, ema_workers=1).ingest(results or [resolved()])

    def count(self, table: str) -> int:
        with closing(sqlite3.connect(self.database)) as connection:
            return connection.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]

    def test_source_specific_user_agents(self) -> None:
        self.assertEqual(self.policy.user_agent, 'curl/8.18.0')
        for user_agent in ('curl/8.18.0', 'custom-ema-agent'):
            with self.subTest(user_agent=user_agent):
                self.policy.user_agent = user_agent

                def handler(request: httpx.Request) -> httpx.Response:
                    if request.url.host == 'www.ema.europa.eu':
                        self.assertEqual(request.headers['user-agent'], user_agent)
                        return response()
                    self.assertEqual(request.headers['user-agent'],
                                     'drug-information-rag/0.1 (offline RCP ingestion)')
                    return response(HTML, content_type='text/html')

                result = self.ingest(handler, [resolved(), self.html])
                self.assertEqual(result.failures, ())

    def test_200_is_one_attempt_without_wait(self) -> None:
        result = self.ingest(lambda _: response())
        self.assertEqual(self.starts, [0])
        self.assertEqual(self.time.waits, [])
        self.assertEqual(result.ema_http.requests, 1)
        self.assertEqual(result.ema_http.additional_attempts, 0)
        self.assertEqual(result.ema_http.responses_429, 0)
        self.assertEqual(len(result.validated_documents), 1)

    def test_retry_after_headers_and_minimum_interval_use_later_deadline(self) -> None:
        for header, expected in [('12', 12), ('12.5', 12.5), ('120', 120), ('2', 5), ('0', 5),
                                 (None, 60), ('invalid', 60), ('-1', 60), ('NaN', 60),
                                 (format_datetime(NOW + timedelta(seconds=90), usegmt=True), 90),
                                 (format_datetime(NOW - timedelta(seconds=90), usegmt=True), 5)]:
            with self.subTest(header=header):
                self.time = FakeTime()
                self.policy = EmaHttpPolicy(minimum_interval=5, max_backoff=60, jitter=lambda low, high: high,
                                    monotonic=self.time.monotonic, sleep=self.time.sleep,
                                            wall_clock=self.time.wall)
                self.starts.clear()
                calls = 0
                def handler(_: httpx.Request) -> httpx.Response:
                    nonlocal calls
                    calls += 1
                    return response(status=429, headers={} if header is None else {'Retry-After': header}) if calls == 1 else response()
                result = self.ingest(handler)
                self.assertEqual(self.starts, [0, expected])
                self.assertEqual(self.time.waits, [expected])
                self.assertEqual(result.ema_http.responses_429, 1)
                self.assertEqual(result.ema_http.additional_attempts, 1)
                self.assertEqual(result.ema_http.succeeded_after_retry, 1)
                self.assertEqual(result.ema_http.exhausted_acquisitions, 0)
                self.assertEqual(result.ema_http.retry_wait_seconds,
                                 min(expected, 2 if header == '2' else 0 if expected == 5 else expected))
                self.assertEqual(len(result.outcomes), 1)
                self.assertEqual(len(result.failures), 0)

    def test_three_429s_record_one_failure_and_cool_down_next_document(self) -> None:
        other = resolved('00000002', RcpReference('EMA', 'PDF', EMA.replace('example-', 'zzz-'), 'fr'))
        result = self.ingest(lambda request: response(status=429) if str(request.url) == EMA else response(),
                             [resolved(), other])
        self.assertEqual(self.starts, [0, 60, 120, 180])
        self.assertEqual(result.ema_http.requests, 4)
        self.assertEqual(result.ema_http.additional_attempts, 2)
        self.assertEqual(result.ema_http.responses_429, 3)
        self.assertEqual(result.ema_http.exhausted_acquisitions, 1)
        self.assertEqual(result.ema_http.retry_wait_seconds, 180)
        self.assertEqual(len(result.failures), 1)
        self.assertEqual(result.failures[0].acquisition.http_status, 429)
        self.assertIn('3 attempts', result.failures[0].acquisition.error_message or '')
        self.assertEqual(self.count('bdpm_rcp_acquisition'), 2)
        self.assertEqual(self.count('bdpm_rcp_document_raw'), 1)

    def test_other_http_and_transport_errors_are_not_retried(self) -> None:
        for status in (400, 403, 404, 500, 503):
            with self.subTest(status=status):
                result = self.ingest(lambda _: response(status=status))
                self.assertEqual(result.ema_http.requests, 1)
                self.assertEqual(result.ema_http.additional_attempts, 0)
                self.assertEqual(result.ema_http.exhausted_acquisitions, 0)
                self.assertEqual(result.failures[0].acquisition.http_status, status)
        def timeout(_: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout('offline test')
        result = self.ingest(timeout)
        self.assertEqual(result.ema_http.requests, 1)
        self.assertEqual(result.failures[0].acquisition.error_code, 'TIMEOUT')

    def test_minimum_interval_covers_distinct_urls_and_redirect_requests(self) -> None:
        target = EMA.replace('example-', 'target-')
        other = resolved('00000002', RcpReference('EMA', 'PDF', EMA.replace('example-', 'zzz-'), 'fr'))
        result = self.ingest(lambda request: response(status=302, headers={'Location': target})
                             if str(request.url) == EMA else response(), [resolved(), other])
        self.assertEqual(self.starts, [0, 5, 10])
        self.assertEqual(result.ema_http.requests, 3)
        self.assertEqual(result.ema_http.additional_attempts, 0)
        self.assertEqual(result.ema_http.retry_wait_seconds, 0)
        self.assertEqual(len(result.validated_documents), 2)

    def test_shared_default_policy_carries_cooldown_between_ingesters(self) -> None:
        self.policy.max_attempts = 1
        with patch('drug_data_sync.bdpm.rcp_ingestion.DEFAULT_EMA_POLICY', self.policy):
            for status in (429, 200):
                with httpx.Client(transport=httpx.MockTransport(lambda _: response(status=status))) as client:
                    ingester = RcpDocumentIngester(client, self.catalog, snapshot_id='first')
                    self.assertIs(ingester.ema_policy, self.policy)
                    ingester.ingest([resolved()])
        self.assertEqual(self.time.waits, [60])
        self.assertEqual(len(self.catalog.for_cis('00000001', snapshot_id='first', include_failures=True)), 2)

    def test_html_persists_while_ema_is_waiting(self) -> None:
        waiting, persisted = Event(), Event()
        original_record = self.catalog.record
        def record(*args, **kwargs):
            acquisition_id = original_record(*args, **kwargs)
            if args[2][0].source == 'BDPM':
                persisted.set()
            return acquisition_id
        def sleep(seconds: float) -> None:
            waiting.set()
            self.assertTrue(persisted.wait(timeout=3), 'HTML was blocked by EMA cooldown')
            self.time.sleep(seconds)
        self.policy.sleep = sleep
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host != 'www.ema.europa.eu':
                self.assertTrue(waiting.wait(timeout=3))
                return response(HTML, content_type='text/html')
            return response(status=429) if len(self.starts) == 1 else response()
        with patch.object(self.catalog, 'record', side_effect=record):
            result = self.ingest(handler, [resolved(), self.html])
        self.assertEqual(len(result.validated_documents), 2)
        self.assertEqual(result.bdpm_http.requests, 1)
        self.assertEqual(result.ema_http.succeeded_after_retry, 1)

    def test_ema_persists_while_html_download_is_blocked(self) -> None:
        persisted = Event()
        original_record = self.catalog.record
        def record(*args, **kwargs):
            acquisition_id = original_record(*args, **kwargs)
            if args[2][0].source == 'EMA':
                persisted.set()
            return acquisition_id
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == 'www.ema.europa.eu':
                return response()
            self.assertTrue(persisted.wait(timeout=3), 'EMA was blocked by HTML download')
            return response(HTML, content_type='text/html')
        with patch.object(self.catalog, 'record', side_effect=record):
            result = self.ingest(handler, [resolved(), self.html])
        self.assertEqual(len(result.validated_documents), 2)

    def test_exhausted_ema_does_not_interrupt_html_and_can_retry_next_run(self) -> None:
        first = self.ingest(lambda request: response(status=429) if request.url.host == 'www.ema.europa.eu'
                            else response(HTML, content_type='text/html'), [resolved(), self.html])
        self.assertEqual(len(first.failures), 1)
        self.assertEqual(len(first.validated_documents), 1)
        self.assertEqual(first.ema_http.exhausted_acquisitions, 1)
        second = self.ingest(lambda _: response())
        self.assertEqual(len(second.validated_documents), 1)
        history = self.catalog.for_cis('00000001', snapshot_id='first', include_failures=True)
        self.assertEqual(len(history), 2)
        self.assertEqual(history[0].acquisition.http_status, 429)
        self.assertTrue(history[1].acquisition.is_validated)

    def test_simultaneous_completions_preserve_serial_writes_hashes_and_associations(self) -> None:
        barrier = Barrier(2, timeout=3)
        original_record = self.catalog.record
        active, maximum = 0, 0
        lock = Lock()
        def record(*args, **kwargs):
            nonlocal active, maximum
            with lock:
                active += 1
                maximum = max(maximum, active)
            try:
                return original_record(*args, **kwargs)
            finally:
                with lock:
                    active -= 1
        def handler(request: httpx.Request) -> httpx.Response:
            barrier.wait()
            return response() if request.url.host == 'www.ema.europa.eu' else response(HTML, content_type='text/html')
        with patch.object(self.catalog, 'record', side_effect=record):
            result = self.ingest(handler, [resolved(), resolved('00000002'), self.html])
        self.assertEqual(maximum, 1)
        self.assertEqual(len(result.outcomes), 2)
        self.assertEqual(self.count('bdpm_rcp_association'), 3)
        self.assertEqual(self.count('bdpm_rcp_document_raw'), 2)
        for outcome in result.outcomes:
            self.assertTrue(outcome.acquisition.is_validated)
            content = self.catalog.read(outcome.acquisition.sha256 or '')
            self.assertIn(content, (HTML, PDF))
        with closing(sqlite3.connect(self.database)) as connection:
            self.assertEqual(connection.execute('PRAGMA foreign_key_check').fetchall(), [])
            self.assertEqual(connection.execute('PRAGMA integrity_check').fetchall(), [('ok',)])
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='trigger' AND tbl_name LIKE 'bdpm_rcp_%'").fetchone()[0], 6)
            with self.assertRaisesRegex(sqlite3.IntegrityError, 'immutable'):
                connection.execute('DELETE FROM bdpm_rcp_acquisition')

    def test_existing_refresh_policy_keeps_history_and_deduplicates_bytes(self) -> None:
        for _ in range(2):
            result = self.ingest(lambda _: response(), [resolved(), resolved('00000002')])
            self.assertEqual(result.ema_http.requests, 1)
            self.assertEqual(len(result.outcomes), 1)
        self.assertEqual(self.count('bdpm_rcp_document_raw'), 1)
        self.assertEqual(self.count('bdpm_rcp_acquisition'), 2)
        self.assertEqual(self.count('bdpm_rcp_association'), 4)

    def test_batch_statistics_count_documents_not_retry_attempts(self) -> None:
        ema_calls = 0
        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal ema_calls
            if request.url.host == 'www.ema.europa.eu':
                ema_calls += 1
                return response(status=429) if ema_calls < 3 else response()
            return response(f'<a href="{EMA}">RCP</a>'.encode(), content_type='text/html') if str(request.url) == bdpm_page_url('00000001') else response(HTML, content_type='text/html')
        ticks = iter([10.0, 140.0])
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            report = run_rcp_batch(resolver=RcpResolver(client), ingester=RcpDocumentIngester(
                client, self.catalog, snapshot_id='first', ema_policy=self.policy), monotonic=lambda: next(ticks))
        statistics = report.statistics
        self.assertEqual(statistics.total_cis_processed, 2)
        self.assertEqual(statistics.ingestion_attempts, 2)
        self.assertEqual(statistics.successful_acquisitions, 2)
        self.assertEqual(statistics.unique_documents_acquired_this_run, 2)
        self.assertEqual(statistics.unique_stored_logical_documents, 2)
        self.assertEqual(statistics.ema_http.requests, 3)
        self.assertEqual(statistics.ema_http.responses_429, 2)
        self.assertEqual(statistics.ema_http.additional_attempts, 2)
        self.assertEqual(statistics.ema_http.succeeded_after_retry, 1)
        self.assertEqual(statistics.ema_http.retry_wait_seconds, 120)
        self.assertEqual(statistics.bdpm_http.requests, 1)
        self.assertEqual(statistics.elapsed_seconds, 130)

    def test_bdpm_429_has_no_new_retry_or_delay(self) -> None:
        result = self.ingest(lambda _: response(status=429), [self.html])
        self.assertEqual(result.bdpm_http.requests, 1)
        self.assertEqual(result.bdpm_http.additional_attempts, 0)
        self.assertEqual(result.ema_http.requests, 0)
        self.assertEqual(self.time.waits, [])

    def test_multiple_ingesters_share_pacing_and_serialized_storage(self) -> None:
        def acquire(cis: str) -> RcpIngestionResult:
            return self.ingest(lambda _: response(), [resolved(cis)])
        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(acquire, cis) for cis in ('00000001', '00000002')]
            results = [future.result() for future in futures]
        self.assertEqual(self.starts, [0, 5])
        self.assertEqual(sum(result.ema_http.requests for result in results), 2)
        self.assertEqual(self.count('bdpm_rcp_acquisition'), 2)
        self.assertEqual(self.count('bdpm_rcp_association'), 2)
        self.assertEqual(self.count('bdpm_rcp_document_raw'), 1)

    def test_configurable_policy_and_invalid_parameters(self) -> None:
        self.policy = EmaHttpPolicy(minimum_interval=2, fallback_delay=7, max_attempts=2, jitter=lambda low, high: high,
            monotonic=self.time.monotonic, sleep=self.time.sleep, wall_clock=self.time.wall)
        result = self.ingest(lambda _: response(status=429))
        self.assertEqual(self.starts, [0, 7])
        self.assertEqual(result.ema_http.exhausted_acquisitions, 1)
        self.policy.retry_status = 503
        result = self.ingest(lambda _: response(status=503))
        self.assertEqual(result.ema_http.additional_attempts, 1)
        self.assertEqual(result.ema_http.responses_429, 0)
        for kwargs in ({'minimum_interval': -1}, {'fallback_delay': float('inf')},
                       {'minimum_interval': float('nan')}, {'max_attempts': 0}, {'retry_status': 200}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                EmaHttpPolicy(**kwargs)
