"""Offline acquisition tests: synthetic envelopes, no pharmaceutical fixtures/network."""

from datetime import datetime
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx

from drug_data_sync.ammps.downloader import (
    SOURCES, SnapshotDownloader, SnapshotError, atomic_write, inspect_page, snapshot_lock,
)


def html_page(source, number=1, total=1, *, payload=None, encoding="utf-8", empty=False):
    # Only structural markers and opaque content; no medicine parsing is exercised.
    text = payload if payload is not None else f"opaque source {source} page {number} é  \r\n"
    if source == "medicines":
        rows = "" if empty else f"<tr><td>{text}</td></tr>"
        content = f'<table id="medicamentsTable"><tbody>{rows}</tbody></table>'
    elif source == "generics":
        content = "" if empty else ('<section class="rmmg-substance-card">'
                  f'<div class="rmmg-group-title">{text}</div><table><tbody></tbody></table></section>')
    else:
        content = "" if empty else f'<div class="medicament-card" data-bs-target="#opaque">{text}</div>'
    links = ''.join(f'<li><a href="?page={page}">{page}</a></li>'
                    for page in range(1, total + 1) if page != number)
    return (f'<!DOCTYPE html><html><body><div class="ammps-results-count"><strong>{total}</strong></div>{content}<ul class="pagination">'
            f'<li aria-current="page"><span>{number}</span></li>{links}</ul></body></html>').encode(encoding)


def response(body=b"", status=200, content_type="text/html; charset=utf-8", **headers):
    return httpx.Response(status, stream=httpx.ByteStream(body),
                          headers={"Content-Type": content_type, **headers})


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / 'snapshots'
        self.requests = []
        self.delays = []

    def client(self, handler=None, total=1):
        def respond(request):
            source = next(name for name, url in SOURCES.items()
                          if request.url.path == httpx.URL(url).path)
            number = int(request.url.params['page'])
            self.requests.append((source, number))
            self.assertEqual(request.headers['Accept-Encoding'], 'identity')
            return handler(source, number, request) if handler else response(html_page(source, number, total))
        client = httpx.Client(transport=httpx.MockTransport(respond))
        self.addCleanup(client.close)
        return client

    def acquire(self, handler=None, total=1, resume=None, page_limit=None):
        return SnapshotDownloader(self.client(handler, total), sleep=self.delays.append).acquire(
            self.root, resume=resume, page_limit=page_limit)

    def directory(self):
        return next(self.root.iterdir())

    def manifest(self):
        return json.loads((self.directory() / 'manifest.json').read_text())

    def interrupt(self, source='medicines', page=2, total=2):
        def handler(name, number, request):
            if (name, number) == (source, page):
                return response(status=503)
            return response(html_page(name, number, total))
        with self.assertRaises(SnapshotError):
            self.acquire(handler)
        return self.directory()

    def test_complete_snapshot_exact_bytes_layout_and_manifest(self):
        directory = self.acquire(total=2)
        self.assertRegex(directory.name, r'^\d{8}T\d{6}\.\d{6}Z$')
        manifest = self.manifest()
        self.assertEqual(manifest['version'], 2)
        self.assertEqual(manifest['status'], 'complete')
        self.assertIsNotNone(manifest['completed_at'])
        self.assertIsNotNone(datetime.fromisoformat(manifest['created_at']).tzinfo)
        self.assertEqual(self.requests, [(source, page) for source in SOURCES for page in (1, 2)])
        self.assertEqual(self.delays, [1.5] * 5)
        for source, state in manifest['sources'].items():
            self.assertEqual(state['url'], SOURCES[source])
            self.assertEqual((state['expected_page_count'], state['downloaded_page_count']), (2, 2))
            self.assertEqual(state['status'], 'complete')
            self.assertEqual(state['missing_page_ranges'], [])
            self.assertEqual(state['failed_pages'], {})
            for page in (1, 2):
                body = (directory / source / f'page-{page:04d}.html').read_bytes()
                self.assertEqual(body, html_page(source, page, 2))
                self.assertEqual(state['pages'][str(page)]['sha256'], hashlib.sha256(body).hexdigest())
                self.assertNotIn('page_size', state)
                self.assertNotIn('missing_pages', state)
                self.assertEqual(set(state['pages'][str(page)]), {
                    'page_size', 'content_sha256', 'encoding', 'downloaded_at',
                    'attempts', 'size_bytes', 'sha256'})

    def test_page_limit_bounds_every_source_without_changing_expected_totals(self):
        directory = self.acquire(total=5, page_limit=3)
        manifest = self.manifest()
        self.assertEqual(self.requests, [(source, number) for source in SOURCES for number in (1, 2, 3)])
        self.assertEqual(manifest['status'], 'partial')
        self.assertIsNone(manifest['completed_at'])
        self.assertEqual(manifest['page_limit_per_source'], 3)
        for source, state in manifest['sources'].items():
            self.assertEqual(state['expected_page_count'], 5)
            self.assertEqual(state['downloaded_page_count'], 3)
            self.assertEqual(state['status'], 'in_progress')
            self.assertEqual(state['missing_page_ranges'], [[4, 5]])
            self.assertEqual(len(list((directory / source).glob('*.html'))), 3)

    def test_bounded_resume_validates_cache_without_network_or_page_file_changes(self):
        directory = self.acquire(total=5, page_limit=3)
        before = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in directory.rglob('*.html')}
        self.requests.clear()
        self.acquire(total=5, resume=directory, page_limit=3)
        self.assertEqual(self.requests, [])
        self.assertEqual(before, {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in before})
        self.assertEqual(self.manifest()['status'], 'partial')

    def test_limit_above_source_size_still_completes_and_unbounded_resume_can_finish(self):
        directory = self.acquire(total=2, page_limit=1)
        self.requests.clear()
        self.acquire(total=2, resume=directory)
        self.assertEqual(self.requests, [(source, 2) for source in SOURCES])
        self.assertEqual(self.manifest()['status'], 'complete')
        self.assertIsNone(self.manifest()['page_limit_per_source'])
        self.root = self.root / 'another-root'
        self.acquire(total=2, page_limit=3)
        self.assertEqual(self.manifest()['status'], 'complete')

    def test_invalid_limit_is_rejected_before_creating_files_or_requesting(self):
        for limit in (0, -1):
            with self.subTest(limit=limit), self.assertRaisesRegex(ValueError, 'positive'):
                self.acquire(page_limit=limit)
        self.assertEqual(self.requests, [])
        self.assertFalse(self.root.exists())

    def test_missing_ranges_are_sorted_compact_and_preserve_separate_gaps(self):
        state = {'expected_page_count': 12, 'pages': {key: {} for key in ('11', '2', '6', '3', '10')}}
        SnapshotDownloader.refresh(state)
        self.assertEqual(state['missing_page_ranges'], [[1, 1], [4, 5], [7, 9], [12, 12]])
        self.assertEqual(state['downloaded_page_count'], 5)
        state['pages'] = dict(reversed(list(state['pages'].items())))
        SnapshotDownloader.refresh(state)
        self.assertEqual(state['missing_page_ranges'], [[1, 1], [4, 5], [7, 9], [12, 12]])
        state['pages'] = {}
        SnapshotDownloader.refresh(state)
        self.assertEqual(state['missing_page_ranges'], [[1, 12]])
        state['pages'] = {str(number): {} for number in range(1, 13)}
        SnapshotDownloader.refresh(state)
        self.assertEqual(state['missing_page_ranges'], [])
        self.assertEqual(state['status'], 'complete')
        state['expected_page_count'] = 10000
        state['pages'] = {'9999': {}, '5000': {}, '1': {}}
        SnapshotDownloader.refresh(state)
        self.assertEqual(state['missing_page_ranges'], [[2, 4999], [5001, 9998], [10000, 10000]])

    def test_resume_recomputes_noncontiguous_ranges_from_validated_files(self):
        directory = self.acquire(total=8, page_limit=6)
        for number in (2, 4, 5):
            (directory / 'medicines' / f'page-{number:04d}.html').unlink()
        self.requests.clear()
        self.acquire(total=8, resume=directory, page_limit=1)
        state = self.manifest()['sources']['medicines']
        self.assertEqual(self.requests, [])
        self.assertEqual(state['downloaded_page_count'], 3)
        self.assertEqual(state['missing_page_ranges'], [[2, 2], [4, 5], [7, 8]])
        self.acquire(total=8, resume=directory, page_limit=6)
        self.assertEqual(self.requests, [('medicines', 2), ('medicines', 4), ('medicines', 5)])
        state = self.manifest()['sources']['medicines']
        self.assertEqual(state['missing_page_ranges'], [[7, 8]])
        self.assertEqual(state['failed_pages'], {})

    def test_missing_first_page_does_not_force_valid_later_pages_to_redownload(self):
        directory = self.acquire(total=5, page_limit=3)
        (directory / 'medicines/page-0001.html').unlink()
        self.requests.clear()
        self.acquire(total=5, resume=directory, page_limit=3)
        self.assertEqual(self.requests, [('medicines', 1)])
        self.assertEqual(self.manifest()['sources']['medicines']['missing_page_ranges'], [[4, 5]])

    def test_nominal_size_is_recovered_from_page_metadata_for_short_last_page(self):
        def handler(source, number, request):
            body = html_page(source, number, 2)
            if source == 'medicines':
                body = body.replace(b'<strong>2</strong>', b'<strong>3</strong>')
                if number == 1:
                    body = body.replace(b'</tbody>', b'<tr><td>second opaque item</td></tr></tbody>')
            return response(body)
        directory = self.acquire(handler, page_limit=1)
        self.requests.clear()
        self.acquire(handler, resume=directory, page_limit=2)
        self.assertEqual(self.requests, [(source, 2) for source in SOURCES])
        state = self.manifest()['sources']['medicines']
        self.assertNotIn('page_size', state)
        self.assertEqual(state['reported_total_count'], 3)
        self.assertEqual([entry['page_size'] for entry in state['pages'].values()], [2, 2])
        self.assertEqual(self.manifest()['status'], 'complete')

    def test_legacy_manifest_is_refused_without_migration_or_http(self):
        directory = self.acquire(total=2, page_limit=1)
        manifest = self.manifest()
        manifest['version'] = 1
        atomic_write(directory / 'manifest.json', json.dumps(manifest).encode())
        before = (directory / 'manifest.json').read_bytes()
        self.requests.clear()
        with self.assertRaisesRegex(SnapshotError, 'Unsupported manifest version'):
            self.acquire(resume=directory, page_limit=1)
        self.assertEqual(self.requests, [])
        self.assertEqual((directory / 'manifest.json').read_bytes(), before)

    def test_non_utf8_body_is_saved_without_reencoding_or_line_changes(self):
        def handler(source, number, request):
            return response(html_page(source, encoding='iso-8859-1'), content_type='text/html; charset=iso-8859-1')
        directory = self.acquire(handler)
        for source in SOURCES:
            self.assertEqual((directory / source / 'page-0001.html').read_bytes(),
                             html_page(source, encoding='iso-8859-1'))

    def test_distinct_runs_do_not_overwrite_previous_snapshot(self):
        first = self.acquire()
        original = (first / 'manifest.json').read_bytes()
        second = self.acquire()
        self.assertNotEqual(first, second)
        self.assertEqual((first / 'manifest.json').read_bytes(), original)

    def test_completed_snapshot_is_immutable_on_resume(self):
        directory = self.acquire()
        before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in directory.rglob('*') if p.is_file()}
        self.requests.clear()
        with self.assertRaisesRegex(SnapshotError, 'immutable'):
            self.acquire(resume=directory)
        self.assertEqual(self.requests, [])
        self.assertEqual(before, {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in before})

    def test_transient_network_and_5xx_have_bounded_backoff(self):
        attempts = 0
        def handler(source, number, request):
            nonlocal attempts
            if source == 'medicines':
                attempts += 1
                if attempts == 1:
                    raise httpx.ReadTimeout('controlled timeout', request=request)
                if attempts == 2:
                    return response(status=503)
            return response(html_page(source))
        self.acquire(handler)
        self.assertEqual(attempts, 3)
        self.assertIn(2, self.delays)
        self.assertIn(4, self.delays)
        self.assertEqual(self.manifest()['sources']['medicines']['pages']['1']['attempts'], 3)

    def test_429_respects_retry_after(self):
        calls = 0
        def handler(source, number, request):
            nonlocal calls
            calls += 1
            if calls == 1:
                return response(status=429, **{'Retry-After': '7'})
            return response(html_page(source))
        self.acquire(handler)
        self.assertEqual(self.delays[0], 7)
        self.assertEqual(len(self.requests), 4)

    def test_excessive_retry_after_stops_without_retrying_early(self):
        with self.assertRaisesRegex(SnapshotError, 'resume later'):
            self.acquire(lambda *args: response(status=429, **{'Retry-After': '120'}))
        self.assertEqual(self.requests, [('medicines', 1)])
        self.assertEqual(self.manifest()['status'], 'failed')

    def test_persistent_5xx_records_failed_and_missing_pages(self):
        with self.assertRaisesRegex(SnapshotError, 'after 3 attempts'):
            self.acquire(lambda *args: response(status=502))
        self.assertEqual(self.requests, [('medicines', 1)] * 3)
        state = self.manifest()['sources']['medicines']
        self.assertIsNone(state['expected_page_count'])
        self.assertEqual(state['downloaded_page_count'], 0)
        self.assertEqual(state['missing_page_ranges'], [[1, 1]])
        self.assertEqual(state['failed_pages']['1']['attempts'], 3)
        self.assertEqual(list((self.directory() / 'medicines').glob('*.html')), [])

    def test_403_redirect_and_permanent_client_errors_stop_immediately(self):
        for status in (403, 302, 404):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as temporary:
                self.root = Path(temporary) / 'snapshots'
                self.requests.clear()
                with self.assertRaisesRegex(SnapshotError, str(status)):
                    self.acquire(lambda *args: response(status=status))
                self.assertEqual(len(self.requests), 1)

    def test_rejects_non_html_compressed_empty_and_unrecognized_responses(self):
        cases = [lambda source: response(html_page(source), content_type='application/json'),
                 lambda source: response(html_page(source), **{'Content-Encoding': 'gzip'}),
                 lambda source: response(b' \n\t'),
                 lambda source: response(b'<html>Access denied</html>'),
                 lambda source: response(html_page(source, empty=True))]
        for handler in cases:
            with self.subTest(handler=handler), tempfile.TemporaryDirectory() as temporary:
                self.root = Path(temporary) / 'snapshots'
                self.requests.clear()
                with self.assertRaises(SnapshotError):
                    self.acquire(lambda source, *args: handler(source))
                self.assertEqual(len(self.requests), 1)

    def test_wrong_active_page_stops_and_preserves_first_page(self):
        def handler(source, number, request):
            return response(html_page(source, 1, 2))
        with self.assertRaisesRegex(SnapshotError, 'active page'):
            self.acquire(handler)
        state = self.manifest()['sources']['medicines']
        self.assertEqual(state['expected_page_count'], 2)
        self.assertEqual(state['downloaded_page_count'], 1)
        self.assertEqual(state['missing_page_ranges'], [[2, 2]])

    def test_repeated_listing_despite_different_page_chrome_is_rejected(self):
        def handler(source, number, request):
            return response(html_page(source, number, 2, payload='same opaque listing'))
        with self.assertRaisesRegex(SnapshotError, 'Repeated listing'):
            self.acquire(handler)
        self.assertEqual(self.requests, [('medicines', 1), ('medicines', 2)])
        self.assertFalse((self.directory() / 'medicines/page-0002.html').exists())

    def test_page_count_change_is_not_silently_accepted(self):
        def handler(source, number, request):
            return response(html_page(source, number, 2 if number == 1 else 3))
        with self.assertRaisesRegex(SnapshotError, 'Page count changed'):
            self.acquire(handler)
        self.assertEqual(self.manifest()['sources']['medicines']['expected_page_count'], 2)

    def test_later_sliding_window_retains_established_total_for_all_sources(self):
        for source in SOURCES:
            body = html_page(source, 3, 10)
            for page in (1, 5, 6, 7, 8, 9, 10):
                body = body.replace(f'<li><a href="?page={page}">{page}</a></li>'.encode(), b'')
            with self.subTest(source=source):
                metadata = inspect_page(body, 'utf-8', source, 3, 10, 1, 10)
                self.assertEqual(metadata['expected_page_count'], 10)
                self.assertEqual(metadata['reported_total_count'], 10)
                self.assertEqual(metadata['page_size'], 1)
                with self.assertRaisesRegex(SnapshotError, 'First page'):
                    inspect_page(body, 'utf-8', source, 3, None, 1, 10)

    def test_later_sliding_window_still_rejects_invalid_source_metadata(self):
        for source in SOURCES:
            body = html_page(source, 2, 4).replace(b'<li><a href="?page=4">4</a></li>', b'')
            invalid_cases = [
                body.replace(b'?page=3', b'?page=5'),
                body.replace(b'?page=3', b'?page=0'),
                body.replace(b'?page=3', b'https://unexpected.example/?page=3'),
                body.replace(b'aria-current="page"><span>2', b'aria-current="page"><span>3'),
                body.replace(b'<strong>4</strong>', b'<strong>3</strong>'),
            ]
            for invalid in invalid_cases:
                with self.subTest(source=source, body=invalid), self.assertRaises(SnapshotError):
                    inspect_page(invalid, 'utf-8', source, 2, 4, 1, 4)
            short_page = body.replace(b'<strong>4</strong>', b'<strong>8</strong>')
            with self.subTest(source=source), self.assertRaisesRegex(SnapshotError, 'Listing size'):
                inspect_page(short_page, 'utf-8', source, 2, 4, 2, 8)

    def test_download_and_resume_accept_later_windows_without_refetching_valid_pages(self):
        fail = True
        def handler(source, number, request):
            if fail and (source, number) == ('medicines', 3):
                return response(status=503)
            body = html_page(source, number, 4)
            if number == 2:
                body = body.replace(b'<li><a href="?page=4">4</a></li>', b'')
            return response(body)
        with self.assertRaises(SnapshotError):
            self.acquire(handler)
        directory = self.directory()
        self.assertEqual(self.manifest()['sources']['medicines']['downloaded_page_count'], 2)
        fail = False
        self.requests.clear()
        self.acquire(handler, resume=directory)
        self.assertNotIn(('medicines', 1), self.requests)
        self.assertNotIn(('medicines', 2), self.requests)
        self.assertEqual(self.manifest()['status'], 'complete')
        for state in self.manifest()['sources'].values():
            self.assertEqual(state['expected_page_count'], 4)
            self.assertEqual(state['downloaded_page_count'], 4)

    def test_invalid_pagination_and_empty_envelopes_fail_without_pharmaceutical_parsing(self):
        for source in SOURCES:
            body = html_page(source, 1, 2)
            for invalid in (body.replace(b'?page=2', b'?page=0'),
                            body.replace(b'?page=2', b'https://other.example/?page=2'),
                            body.replace(b'?page=2', b'?page=2&page=3'),
                            html_page(source, empty=True)):
                with self.subTest(source=source, body=invalid), self.assertRaises(SnapshotError):
                    inspect_page(invalid, 'utf-8', source, 1, None)

    def test_advertised_totals_and_page_sizes_are_independently_validated(self):
        for source in SOURCES:
            with self.subTest(source=source):
                wrong_total = html_page(source, 1, 2).replace(b'<strong>2</strong>', b'<strong>8</strong>')
                with self.assertRaisesRegex(SnapshotError, 'advertised total'):
                    inspect_page(wrong_total, 'utf-8', source, 1, None)
                short_page = html_page(source, 2, 2).replace(b'<strong>2</strong>', b'<strong>4</strong>')
                with self.assertRaisesRegex(SnapshotError, 'Listing size mismatch'):
                    inspect_page(short_page, 'utf-8', source, 2, 2, 2, 4)
                changed_total = html_page(source, 1, 2).replace(b'<strong>2</strong>', b'<strong>3</strong>')
                with self.assertRaisesRegex(SnapshotError, 'result count changed'):
                    inspect_page(changed_total, 'utf-8', source, 1, 2, 2, 4)

    def test_empty_generic_member_table_is_valid_raw_group_envelope(self):
        self.assertEqual(inspect_page(html_page('generics'), 'utf-8', 'generics', 1, None)['expected_page_count'], 1)

    def test_resume_skips_valid_pages_and_preserves_original_bytes_and_metadata(self):
        directory = self.interrupt()
        first = directory / 'medicines/page-0001.html'
        before = (first.read_bytes(), first.stat().st_mtime_ns)
        entry = self.manifest()['sources']['medicines']['pages']['1']
        self.requests.clear()
        self.acquire(total=2, resume=directory)
        self.assertNotIn(('medicines', 1), self.requests)
        self.assertEqual(len(self.requests), 5)
        self.assertEqual(before, (first.read_bytes(), first.stat().st_mtime_ns))
        self.assertEqual(self.manifest()['sources']['medicines']['pages']['1'], entry)
        self.assertEqual(self.manifest()['status'], 'complete')
        self.assertEqual(self.manifest()['sources']['medicines']['failed_pages'], {})

    def test_resume_adopts_a_page_renamed_before_manifest_completion(self):
        directory = self.interrupt()
        manifest = self.manifest()
        state = manifest['sources']['medicines']
        entry = state['pages'].pop('1')
        state['pending_page'] = {'number': 1, 'metadata': entry}
        SnapshotDownloader.refresh(state)
        atomic_write(directory / 'manifest.json', json.dumps(manifest).encode())
        self.requests.clear()
        self.acquire(total=2, resume=directory)
        self.assertNotIn(('medicines', 1), self.requests)
        self.assertEqual(self.manifest()['status'], 'complete')
        self.assertIsNone(self.manifest()['sources']['medicines']['pending_page'])

    def test_resume_skips_a_previously_completed_source(self):
        directory = self.interrupt(source='generics', page=1, total=1)
        self.requests.clear()
        self.acquire(resume=directory)
        self.assertEqual(self.requests, [('generics', 1), ('withdrawn', 1)])

    def test_corrupt_missing_and_partial_files_are_recovered(self):
        for damage in ('corrupt', 'missing', 'partial'):
            with self.subTest(damage=damage), tempfile.TemporaryDirectory() as temporary:
                self.root = Path(temporary) / 'snapshots'
                directory = self.interrupt()
                first = directory / 'medicines/page-0001.html'
                if damage == 'corrupt':
                    first.write_bytes(b'corrupt')
                elif damage == 'missing':
                    first.unlink()
                else:
                    (directory / 'medicines/page-0002.html.part').write_bytes(b'partial body')
                self.requests.clear()
                self.acquire(total=2, resume=directory)
                self.assertEqual(('medicines', 1) in self.requests, damage != 'partial')
                self.assertEqual(self.manifest()['status'], 'complete')
                self.assertEqual(list(directory.rglob('*.part')), [])

    def test_resume_stops_if_source_pagination_changes(self):
        directory = self.interrupt()
        self.requests.clear()
        with self.assertRaisesRegex(SnapshotError, 'Page count changed'):
            self.acquire(total=3, resume=directory)
        self.assertEqual(self.requests, [('medicines', 2)])
        self.assertEqual(self.manifest()['status'], 'failed')

    def test_keyboard_interrupt_is_resumable(self):
        def handler(source, number, request):
            if number == 2:
                raise KeyboardInterrupt()
            return response(html_page(source, number, 2))
        with self.assertRaises(KeyboardInterrupt):
            self.acquire(handler)
        self.assertEqual(self.manifest()['status'], 'interrupted')
        self.requests.clear()
        self.acquire(total=2, resume=self.directory())
        self.assertNotIn(('medicines', 1), self.requests)
        self.assertEqual(self.manifest()['status'], 'complete')

    def test_atomic_file_failure_leaves_no_accepted_partial_page_and_can_resume(self):
        original = Path.replace
        failed = False
        def replace(path, target):
            nonlocal failed
            if Path(target).name == 'page-0001.html' and not failed:
                failed = True
                raise OSError('controlled disk write failure')
            return original(path, target)
        with patch.object(Path, 'replace', replace), self.assertRaises(OSError):
            self.acquire()
        directory = self.directory()
        self.assertFalse((directory / 'medicines/page-0001.html').exists())
        self.assertTrue((directory / 'medicines/page-0001.html.part').exists())
        state = self.manifest()['sources']['medicines']
        self.assertEqual(state['downloaded_page_count'], 0)
        self.assertEqual(set(state['pending_page']['metadata']), {
            'page_size', 'content_sha256', 'encoding', 'downloaded_at',
            'attempts', 'size_bytes', 'sha256'})
        self.acquire(resume=directory)
        self.assertEqual(self.manifest()['status'], 'complete')

    def test_snapshot_lock_and_foreign_manifest_refuse_requests(self):
        directory = self.interrupt()
        self.requests.clear()
        with snapshot_lock(directory), self.assertRaisesRegex(SnapshotError, 'another process'):
            self.acquire(resume=directory)
        manifest = self.manifest()
        manifest['sources']['medicines']['url'] = 'https://unexpected.example/'
        atomic_write(directory / 'manifest.json', json.dumps(manifest).encode())
        with self.assertRaisesRegex(SnapshotError, 'Manifest identity'):
            self.acquire(resume=directory)
        self.assertEqual(self.requests, [])
