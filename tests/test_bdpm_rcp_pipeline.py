"""Deterministic pipeline races, using events and mock HTTP rather than live hosts."""

from concurrent.futures import CancelledError, ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
import io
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
from drug_data_sync.bdpm.rcp_http import EmaHttpPolicy, RcpHttpStatistics
from drug_data_sync.bdpm.rcp_ingestion import RcpDocumentIngester
from drug_data_sync.bdpm.rcp_progress import RcpProgress
from drug_data_sync.bdpm.rcp_resolver import RcpReference, RcpResolver, bdpm_page_url
from test_bdpm_rcp_http import FakeTime
from test_bdpm_rcp_ingestion import EMA, HTML, NOW, PDF, resolved, response


class EmaAdmissionTests(unittest.TestCase):
    def test_extended_cooldown_is_rechecked_without_holding_lock_during_wait(self):
        clock = FakeTime()
        waiting, release = Event(), Event()
        waits = []
        def sleep(seconds):
            waits.append(seconds)
            if len(waits) == 1:
                waiting.set()
                self.assertTrue(release.wait(3))
            clock.sleep(seconds)
        policy = EmaHttpPolicy(minimum_interval=0.2, monotonic=clock.monotonic, sleep=sleep)
        policy.cooldown('10')
        stats = RcpHttpStatistics()
        def request():
            with policy.request(stats):
                return clock.now
        with ThreadPoolExecutor(max_workers=2) as executor:
            request_future = executor.submit(request)
            try:
                self.assertTrue(waiting.wait(3))
                # This must complete while the other worker is sleeping.
                executor.submit(policy.cooldown, '20').result(timeout=3)
                executor.submit(policy.cooldown, '1').result(timeout=3)
            finally:
                release.set()
            self.assertEqual(request_future.result(timeout=3), 20)
        self.assertEqual(waits, [10, 10])
        self.assertEqual(stats.retry_wait_seconds, 20)

    def test_departures_do_not_accumulate_tokens_after_cooldown(self):
        clock = FakeTime()
        policy = EmaHttpPolicy(monotonic=clock.monotonic, sleep=clock.sleep)
        starts = []
        for index in range(4):
            if index == 1:
                policy.cooldown('10')
            with policy.request(RcpHttpStatistics()):
                starts.append(clock.now)
        for actual, expected in zip(starts, [0, 10, 10.2, 10.4]):
            self.assertAlmostEqual(actual, expected)

    def test_simultaneous_429s_never_shorten_cooldown(self):
        clock = FakeTime()
        policy = EmaHttpPolicy(monotonic=clock.monotonic, sleep=clock.sleep)
        barrier = Barrier(3)
        def publish(value):
            barrier.wait(timeout=3)
            policy.cooldown(value)
        with ThreadPoolExecutor(max_workers=3) as executor:
            futures = [executor.submit(publish, value) for value in ('20', '5', '10')]
            for future in futures:
                future.result(timeout=3)
        with policy.request(RcpHttpStatistics()):
            self.assertEqual(clock.now, 20)

    def test_fallback_backoff_is_bounded_and_retry_after_has_priority(self):
        clock = FakeTime()
        intervals = []
        def jitter(low, high):
            intervals.append((low, high))
            return low
        policy = EmaHttpPolicy(fallback_delay=10, max_backoff=25, jitter=jitter,
                               monotonic=clock.monotonic, sleep=clock.sleep)
        self.assertEqual([policy._retry_delay(None, index) for index in range(4)], [5, 10, 12.5, 12.5])
        self.assertEqual(intervals, [(5, 10), (10, 20), (12.5, 25), (12.5, 25)])
        self.assertEqual(policy._retry_delay('120', 3), 120)

    def test_concurrency_is_shared_across_callers_and_network_is_outside_lock(self):
        policy = EmaHttpPolicy(minimum_interval=0, max_concurrency=2)
        active, maximum = 0, 0
        lock, two_active, release = Lock(), Event(), Event()
        def acquire():
            nonlocal active, maximum
            with policy.request(RcpHttpStatistics()):
                with lock:
                    active += 1
                    maximum = max(maximum, active)
                    if active == 2:
                        two_active.set()
                try:
                    self.assertTrue(release.wait(3))
                finally:
                    with lock:
                        active -= 1
        with ThreadPoolExecutor(max_workers=3) as executor:
            futures = [executor.submit(acquire) for _ in range(3)]
            try:
                self.assertTrue(two_active.wait(3), 'request lock still covers network I/O')
                policy.cooldown('0')
            finally:
                release.set()
            for future in futures:
                future.result(timeout=3)
        self.assertEqual(maximum, 2)

    def test_stop_interrupts_a_real_cooldown_wait(self):
        policy = EmaHttpPolicy()
        stopped, waiting = Event(), Event()
        policy.cooldown('120')
        def request():
            with policy.request(RcpHttpStatistics(), cancelled=stopped,
                                on_wait=lambda *_: waiting.set()):
                self.fail('cooldown was bypassed')
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(request)
            try:
                self.assertTrue(waiting.wait(3))
            finally:
                stopped.set()
            with self.assertRaises(CancelledError):
                future.result(timeout=3)


class RcpPipelineTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / 'bdpm.sqlite'
        source = Path(directory.name) / 'CIS_bdpm.txt'
        source.write_text(''.join(f'{index:08d}' + '\t' * 11 + '\n' for index in range(1, 4)))
        import_cis(source, self.database, snapshot_id='first')
        self.catalog = RcpDocumentCatalog(self.database)
        self.policy = EmaHttpPolicy(minimum_interval=0, fallback_delay=0)

    def count(self, table):
        with closing(sqlite3.connect(self.database)) as connection:
            return connection.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]

    def ingest(self, results, handler=lambda _: response(), **options):
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            return RcpDocumentIngester(client, self.catalog, snapshot_id='first',
                ema_policy=self.policy, queue_capacity=1, clock=lambda: NOW, **options).ingest(results)

    def test_associations_during_download_and_after_commit_reuse_same_id(self):
        downloading, second_registered, committed = Event(), Event(), Event()
        progress = RcpProgress(io.StringIO())
        original_register, original_record = progress.register, self.catalog.record
        calls = []
        def register(result, keys=None):
            original_register(result, keys)
            if result.cis == '00000002':
                second_registered.set()
        def record(*args):
            acquisition_id = original_record(*args)
            committed.set()
            return acquisition_id
        original_associate = self.catalog.associate_existing
        def associate(*args, **kwargs):
            # A late CIS must not appear completed before its association commits.
            self.assertLess(progress.completed, 3)
            return original_associate(*args, **kwargs)
        def resolutions():
            yield resolved()
            self.assertTrue(downloading.wait(3))
            yield resolved('00000002')
            self.assertTrue(committed.wait(3))
            yield resolved('00000003')
            yield resolved('00000003')
        def handler(request):
            calls.append(str(request.url))
            downloading.set()
            self.assertTrue(second_registered.wait(3))
            return response()
        with patch.object(progress, 'register', side_effect=register), \
                patch.object(self.catalog, 'record', side_effect=record), \
                patch.object(self.catalog, 'associate_existing', side_effect=associate):
            result = self.ingest(resolutions(), handler, progress=progress)
        self.assertEqual(calls, [EMA])
        self.assertEqual(self.count('bdpm_rcp_acquisition'), 1)
        self.assertEqual(self.count('bdpm_rcp_association'), 3)
        self.assertEqual({a.cis for a in result.outcomes[0].associations}, {'00000001', '00000002', '00000003'})
        self.assertEqual(progress.completed, 3)
        with closing(sqlite3.connect(self.database)) as connection:
            self.assertEqual(connection.execute(
                'SELECT DISTINCT acquisition_id FROM bdpm_rcp_association').fetchall(), [(1,)])

    def test_late_cis_attaches_to_failure_without_retrying_document(self):
        committed = Event()
        original = self.catalog.record
        def record(*args):
            acquisition_id = original(*args)
            committed.set()
            return acquisition_id
        def resolutions():
            yield resolved()
            self.assertTrue(committed.wait(3))
            yield resolved('00000002')
        with patch.object(self.catalog, 'record', side_effect=record):
            result = self.ingest(resolutions(), lambda _: response(status=503))
        self.assertEqual(result.ema_http.requests, 1)
        self.assertEqual(len(result.failures), 1)
        self.assertEqual(self.count('bdpm_rcp_association'), 2)
        self.assertEqual(self.catalog.for_cis('00000002', snapshot_id='first', include_failures=True)[0].acquisition.http_status, 503)

    def test_invalid_late_provenance_never_attaches_to_valid_acquisition(self):
        committed = Event()
        original = self.catalog.record
        def record(*args):
            acquisition_id = original(*args)
            committed.set()
            return acquisition_id
        def resolutions():
            yield resolved()
            self.assertTrue(committed.wait(3))
            yield replace(resolved('00000002'), source_page_url='https://untrusted.test')
        progress = RcpProgress(io.StringIO())
        with patch.object(self.catalog, 'record', side_effect=record):
            result = self.ingest(resolutions(), progress=progress)
        self.assertEqual(progress.completed, 2)
        self.assertEqual(progress.downloaded, 1)
        self.assertEqual(progress.failed, 1)
        self.assertEqual(result.ema_http.requests, 1)
        self.assertEqual(self.catalog.for_cis('00000002', snapshot_id='first'), ())
        self.assertEqual(result.failures[0].acquisition.error_code, 'INVALID_REFERENCE')

    def test_same_cis_distinct_provenance_is_preserved(self):
        result = self.ingest([resolved(), resolved(reference=RcpReference('EMA', 'PDF', EMA, 'en')), resolved()])
        self.assertEqual(result.ema_http.requests, 1)
        self.assertEqual({a.language for a in result.outcomes[0].associations}, {'fr', 'en'})
        self.assertEqual(self.count('bdpm_rcp_association'), 2)

    def test_batch_acquires_before_resolution_finishes(self):
        committed = Event()
        original = self.catalog.record
        def record(*args):
            acquisition_id = original(*args)
            committed.set()
            return acquisition_id
        def handler(request):
            if request.url.host == 'www.ema.europa.eu':
                return response()
            if str(request.url) == bdpm_page_url('00000002'):
                self.assertTrue(committed.wait(3), 'resolution still waits for the entire corpus')
            return response(f'<a href="{EMA}">RCP</a>'.encode(), content_type='text/html')
        with patch.object(self.catalog, 'record', side_effect=record), httpx.Client(transport=httpx.MockTransport(handler)) as client:
            report = run_rcp_batch(resolver=RcpResolver(client), ingester=RcpDocumentIngester(
                client, self.catalog, snapshot_id='first', ema_policy=self.policy, queue_capacity=1))
        self.assertEqual(report.statistics.total_cis_processed, 3)
        self.assertEqual(report.statistics.cis_with_local_rcp, 3)
        self.assertEqual(report.statistics.ema_http.requests, 1)

    def test_bounded_queues_drain_without_deadlock_and_pool_reaches_five(self):
        active, maximum = 0, 0
        lock, five_active, release = Lock(), Event(), Event()
        def handler(_):
            nonlocal active, maximum
            with lock:
                active += 1
                maximum = max(maximum, active)
                if active == 5:
                    five_active.set()
            try:
                self.assertTrue(release.wait(3))
                return response()
            finally:
                with lock:
                    active -= 1
        results = [resolved(reference=RcpReference('EMA', 'PDF', EMA.replace('example-', f'{i}-'), 'fr')) for i in range(30)]
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(self.ingest, results, handler)
            try:
                self.assertTrue(five_active.wait(3))
            finally:
                release.set()
            result = future.result(timeout=5)
        self.assertEqual(maximum, 5)
        self.assertEqual(len(result.validated_documents), 30)
        self.assertEqual(result.ema_http.requests, 30)

    def test_storage_failure_with_full_queues_stops_every_thread(self):
        results = [resolved(reference=RcpReference('EMA', 'PDF', EMA.replace('example-', f'{i}-'), 'fr')) for i in range(100)]
        with patch.object(self.catalog, 'record', side_effect=sqlite3.OperationalError('test storage failure')):
            with ThreadPoolExecutor(max_workers=1) as executor:
                future = executor.submit(self.ingest, results)
                with self.assertRaisesRegex(sqlite3.OperationalError, 'test storage failure'):
                    future.result(timeout=5)
        self.assertEqual(self.count('bdpm_rcp_acquisition'), 0)

    def test_resolution_interrupt_keeps_commits_and_missing_only_reuses_them(self):
        committed = Event()
        original = self.catalog.record
        def record(*args):
            acquisition_id = original(*args)
            committed.set()
            return acquisition_id
        def resolutions():
            yield resolved()
            self.assertTrue(committed.wait(3))
            raise KeyboardInterrupt()
        with patch.object(self.catalog, 'record', side_effect=record), self.assertRaises(KeyboardInterrupt):
            self.ingest(resolutions())
        self.assertEqual(self.count('bdpm_rcp_acquisition'), 1)
        result = self.ingest([resolved(), resolved('00000002')],
                             lambda _: self.fail('validated RAW should be reused'), missing_only=True)
        self.assertEqual(result.cache.hits, 1)
        self.assertEqual(self.count('bdpm_rcp_acquisition'), 1)
        self.assertEqual(self.count('bdpm_rcp_association'), 2)
        self.assertEqual(self.catalog.read(result.outcomes[0].acquisition.sha256), PDF)

    def test_storage_failure_interrupts_other_workers_in_cooldown(self):
        waiting = Event()
        progress = RcpProgress(io.StringIO())
        original_status = progress.status
        def status(message, **kwargs):
            original_status(message, **kwargs)
            if 'cooldown' in message:
                waiting.set()
        def handler(request):
            if request.url.host == 'www.ema.europa.eu':
                return response(status=429, headers={'Retry-After': '120'})
            self.assertTrue(waiting.wait(3))
            return response(HTML, content_type='text/html')
        html = resolved('00000002', RcpReference('BDPM', 'HTML', bdpm_page_url('00000002'), None))
        with patch.object(progress, 'status', side_effect=status), patch.object(
                self.catalog, 'record', side_effect=sqlite3.OperationalError('disk failure')):
            with ThreadPoolExecutor(max_workers=1) as executor:
                future = executor.submit(self.ingest, [resolved(), html], handler, progress=progress)
                with self.assertRaisesRegex(sqlite3.OperationalError, 'disk failure'):
                    future.result(timeout=5)
