"""Offline acquisition and local-only RAW-document access."""

from collections.abc import Callable, Iterator
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
import hashlib
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import httpx

from drug_data_sync.bdpm.importer import import_cis
from drug_data_sync.bdpm.rcp_catalog import RcpDocumentCatalog
from drug_data_sync.bdpm.rcp_http import EmaHttpPolicy
from drug_data_sync.bdpm.rcp_ingestion import RcpDocumentIngester, RcpIngestionResult
from drug_data_sync.bdpm.rcp_resolver import RcpReference, RcpResolutionResult, bdpm_page_url


EMA = 'https://www.ema.europa.eu/fr/documents/product-information/example-epar-product-information_fr.pdf'
PDF = b'%PDF-1.7\noriginal binary bytes\x00\xff\n%%EOF\n'
HTML = (Path(__file__).parent / 'fixtures' / 'bdpm_rcp_normalization' / 'standard.html').read_text(
    encoding='utf-8').replace('<meta charset="utf-8">', '<meta charset="windows-1252">').encode('cp1252')
NOW = datetime(2026, 11, 3, 12, 0, tzinfo=timezone.utc)


def resolved(cis: str = '00000001', reference: RcpReference | None = None) -> RcpResolutionResult:
    return RcpResolutionResult(cis, bdpm_page_url(cis),
        (reference or RcpReference('EMA', 'PDF', EMA, 'fr'),), 'AVAILABLE', 'OFFICIAL_DOCUMENT_REFERENCES')


def response(content: bytes = PDF, *, content_type: str = 'application/pdf',
             status: int = 200, headers: dict[str, str] | None = None) -> httpx.Response:
    return httpx.Response(status, stream=httpx.ByteStream(content),
                          headers={'content-type': content_type, **(headers or {})})


class RcpIngestionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(patch('drug_data_sync.bdpm.rcp_ingestion.DEFAULT_EMA_POLICY',
                                EmaHttpPolicy(minimum_interval=0)))
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.database = self.root / 'bdpm.sqlite'
        source = self.root / 'CIS_bdpm.txt'
        source.write_bytes(('00000001\t' + '\t'.join([''] * 11) + '\r\n').encode('cp1252'))
        for snapshot in ('first', 'second'):
            import_cis(source, self.database, snapshot_id=snapshot)
        self.catalog = RcpDocumentCatalog(self.database)
        self.requests: list[httpx.Request] = []

    def run_batch(self, results: list[RcpResolutionResult] | None = None, *,
                  handler: Callable[[httpx.Request], httpx.Response] | None = None,
                  snapshot: str = 'first', limit: int = 1024 * 1024,
                  redirects: int = 5) -> RcpIngestionResult:
        def capture(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return handler(request) if handler else response()
        with httpx.Client(transport=httpx.MockTransport(capture)) as client:
            return RcpDocumentIngester(client, self.catalog, snapshot_id=snapshot,
                clock=lambda: NOW, max_response_bytes=limit, max_redirects=redirects).ingest(
                    results if results is not None else [resolved()])

    def count(self, table: str) -> int:
        with closing(sqlite3.connect(self.database)) as connection, connection:
            return int(connection.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0])

    def test_pdf_exact_bytes_hash_and_provenance(self) -> None:
        result = self.run_batch()
        self.assertEqual(result.failures, ())
        digest = hashlib.sha256(PDF).hexdigest()
        self.assertEqual(self.catalog.read(digest), PDF)
        document = self.catalog.for_cis('00000001', snapshot_id='first')[0]
        self.assertEqual(document.acquisition.sha256, digest)
        self.assertEqual(document.acquisition.source_url, EMA)
        self.assertEqual(document.acquisition.response_url, EMA)
        self.assertEqual(document.acquisition.content_type, 'application/pdf')
        self.assertEqual(document.acquisition.retrieved_at, NOW.isoformat())
        self.assertEqual(document.association.source_page_url, bdpm_page_url('00000001'))
        self.assertEqual(document.association.source, 'EMA')
        self.assertEqual(document.association.language, 'fr')

    def test_bdpm_html_preserves_cp1252_original_bytes(self) -> None:
        item = resolved(reference=RcpReference('BDPM', 'HTML', bdpm_page_url('00000001'), None))
        result = self.run_batch([item], handler=lambda _: response(HTML, content_type='text/html; charset=windows-1252'))
        self.assertEqual(result.failures, ())
        self.assertEqual(self.catalog.read(hashlib.sha256(HTML).hexdigest()), HTML)

    def test_same_url_one_download_all_cis_without_duplicate_associations(self) -> None:
        self.run_batch([resolved(), resolved('00000002'), resolved()])
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.count('bdpm_rcp_document_raw'), 1)
        self.assertEqual(self.count('bdpm_rcp_acquisition'), 1)
        self.assertEqual(self.count('bdpm_rcp_association'), 2)
        self.assertEqual(len(self.catalog.for_cis('00000002', snapshot_id='first')), 1)

    def test_different_urls_identical_bytes_one_physical_document(self) -> None:
        other = RcpReference('EMA', 'PDF', EMA.replace('_fr.pdf', '_en.pdf'), 'en')
        self.run_batch([resolved(), resolved('00000002', other)])
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(self.count('bdpm_rcp_document_raw'), 1)
        self.assertEqual(self.count('bdpm_rcp_acquisition'), 2)

    def test_same_url_changed_bytes_preserves_both_versions(self) -> None:
        self.run_batch()
        newer = PDF.replace(b'original', b'new revision')
        self.run_batch(handler=lambda _: response(newer))
        self.assertEqual(self.count('bdpm_rcp_document_raw'), 2)
        self.assertEqual(self.catalog.read(hashlib.sha256(PDF).hexdigest()), PDF)
        self.assertEqual(self.catalog.read(hashlib.sha256(newer).hexdigest()), newer)
        self.assertEqual(len(self.catalog.for_cis('00000001', snapshot_id='first')), 2)

    def test_repeat_records_provenance_without_duplicating_bytes(self) -> None:
        first = self.run_batch()
        second = self.run_batch()
        self.assertEqual(first, second)
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(self.count('bdpm_rcp_document_raw'), 1)
        self.assertEqual(self.count('bdpm_rcp_acquisition'), 2)

    def test_snapshot_isolation_shared_bytes(self) -> None:
        self.run_batch()
        self.assertEqual(self.catalog.for_cis('00000001', snapshot_id='second'), ())
        self.run_batch(snapshot='second')
        self.assertEqual(self.count('bdpm_rcp_document_raw'), 1)
        self.assertEqual(len(self.catalog.for_cis('00000001', snapshot_id='second')), 1)

    def test_invalid_snapshot_fails_before_http(self) -> None:
        with self.assertRaisesRegex(ValueError, 'Unknown BDPM snapshot'):
            self.run_batch(snapshot='absent')
        self.assertEqual(self.requests, [])

    def test_nested_ema_download_success_or_failure_never_uses_generic_fallback(self):
        from tests.test_bdpm_rcp_resolver import candidate,ema_page
        from drug_data_sync.bdpm.rcp_resolver import RcpResolver
        url='https://www.ema.europa.eu/fr/documents/product-information/sitagliptin/metformin-hydrochloride-mylan-epar-product-information_fr.pdf'
        cis='00000001';page=bdpm_page_url(cis)
        for status in (200,404):
            seen=[]
            def handler(request):
                seen.append(str(request.url))
                if str(request.url)==page:
                    return httpx.Response(200,text=ema_page(url)+
                        f'<a href="/medicament/affiche/groupe-generique/{cis}/1785">Groupe générique</a>',
                        headers={'content-type':'text/html; charset=utf-8'})
                self.assertEqual(str(request.url),url)
                return response(status=status)
            with self.subTest(status=status),httpx.Client(transport=httpx.MockTransport(handler)) as client:
                resolved=RcpResolver(client).resolve(candidate(cis))
                result=RcpDocumentIngester(client,self.catalog,snapshot_id='first',clock=lambda:NOW).ingest([resolved])
                self.assertEqual(seen,[page,url])
                if status==404:self.assertEqual(result.failures[0].acquisition.error_code,'HTTP_ERROR')
                else:self.assertFalse(result.failures)

    def test_failed_download_persisted_then_retry_succeeds(self) -> None:
        first = self.run_batch(handler=lambda _: response(status=503))
        self.assertEqual(first.failures[0].acquisition.error_code, 'HTTP_ERROR')
        self.assertEqual(self.catalog.for_cis('00000001', snapshot_id='first'), ())
        self.assertEqual(len(self.catalog.for_cis('00000001', snapshot_id='first', include_failures=True)), 1)
        self.run_batch()
        self.assertEqual(self.count('bdpm_rcp_acquisition'), 2)
        self.assertEqual(len(self.catalog.for_cis('00000001', snapshot_id='first')), 1)

    def test_one_failure_does_not_drop_other_documents(self) -> None:
        other = RcpReference('EMA', 'PDF', EMA.replace('_fr.pdf', '_en.pdf'), 'en')
        result = self.run_batch([resolved(), resolved('00000002', other)],
            handler=lambda request: response(status=404) if str(request.url) == EMA else response())
        self.assertEqual(len(result.outcomes), 2)
        self.assertEqual(len(result.failures), 1)
        self.assertEqual(self.count('bdpm_rcp_document_raw'), 1)

    def test_timeout_and_transport_errors_are_explicit(self) -> None:
        for exception, code in ((httpx.ReadTimeout('slow'), 'TIMEOUT'),
                                (httpx.ConnectError('offline'), 'TRANSPORT_ERROR')):
            with self.subTest(code=code):
                def fail(_: httpx.Request) -> httpx.Response:
                    raise exception
                result = self.run_batch(handler=fail)
                self.assertEqual(result.failures[0].acquisition.error_code, code)
        self.assertEqual(self.count('bdpm_rcp_document_raw'), 0)

    def test_size_limits_declared_and_streamed(self) -> None:
        for headers in ({'content-length': '10000'}, {}):
            with self.subTest(headers=headers):
                result = self.run_batch(handler=lambda _: response(headers=headers), limit=10)
                self.assertEqual(result.failures[0].acquisition.error_code, 'RESPONSE_TOO_LARGE')
        self.assertEqual(self.count('bdpm_rcp_document_raw'), 0)

    def test_invalid_content_types_pdf_envelopes_and_encoding(self) -> None:
        cases: list[tuple[bytes, str, dict[str, str], str]] = [(b'<html>error</html>', 'text/html', {}, 'UNEXPECTED_CONTENT_TYPE'),
                 (b'<html>error</html>', 'application/pdf', {}, 'INVALID_DOCUMENT'),
                 (b'%PDF-1.7\ntruncated', 'application/pdf', {}, 'INVALID_DOCUMENT'),
                 (PDF, 'application/pdf', {'content-encoding': 'gzip'}, 'UNEXPECTED_CONTENT_ENCODING'),
                 (PDF, 'application/pdf', {'content-length': '999'}, 'INVALID_DOCUMENT')]
        for body, kind, headers, code in cases:
            with self.subTest(code=code, body=body):
                result = self.run_batch(handler=lambda _: response(body, content_type=kind, headers=headers))
                self.assertEqual(result.failures[0].acquisition.error_code, code)
        self.assertEqual(self.count('bdpm_rcp_document_raw'), 0)

    def test_html_error_pages_retained_with_explicit_normalization_failure(self) -> None:
        item = resolved(reference=RcpReference('BDPM', 'HTML', bdpm_page_url('00000001'), None))
        for content in (b'<html>Login</html>', b'<html>Server error</html>',
                        f'<a href="{EMA}">RCP</a>'.encode()):
            with self.subTest(content=content):
                result = self.run_batch([item], handler=lambda _: response(content, content_type='text/html'))
                self.assertEqual(result.failures, ())
                self.assertEqual(len(result.normalization_failures), 1)
                self.assertEqual(result.validated_documents, ())
                self.assertEqual(self.catalog.for_cis(item.cis, snapshot_id='first', validated_only=True), ())
                acquisition = result.normalization_failures[0].acquisition
                self.assertIsNone(acquisition.normalized_sha256)
                self.assertEqual(self.catalog.read(acquisition.sha256), content)

    def test_html_http_charset_does_not_override_raw_declaration(self) -> None:
        item = resolved(reference=RcpReference('BDPM', 'HTML', bdpm_page_url('00000001'), None))
        result = self.run_batch([item], handler=lambda _: response(HTML, content_type='text/html; charset=utf-8'))
        self.assertEqual(result.failures, ())
        self.assertEqual(result.normalization_failures, ())
        self.assertTrue(result.outcomes[0].acquisition.is_validated)
        self.assertEqual(self.catalog.read(result.outcomes[0].acquisition.sha256), HTML)

    def test_official_redirect_and_final_url(self) -> None:
        target = EMA + '?download=1'
        result = self.run_batch(handler=lambda request: response() if str(request.url) == target else
                                response(status=302, headers={'location': target}))
        self.assertEqual(result.failures, ())
        self.assertEqual(result.outcomes[0].acquisition.response_url, target)
        self.assertEqual(len(self.requests), 2)

    def test_redirect_outside_official_source_rejected_before_request(self) -> None:
        for target in ('https://evil.example/file.pdf', 'http://www.ema.europa.eu/file.pdf',
                       'https://www.ema.europa.eu/other.pdf', 'https://user@www.ema.europa.eu/file.pdf'):
            with self.subTest(target=target):
                before = len(self.requests)
                result = self.run_batch(handler=lambda _: response(status=302, headers={'location': target}))
                self.assertEqual(result.failures[0].acquisition.error_code, 'REDIRECT_ERROR')
                self.assertEqual(len(self.requests), before + 1)

    def test_redirect_limit_and_missing_location(self) -> None:
        for headers in ({'location': EMA}, {}):
            with self.subTest(headers=headers):
                before = len(self.requests)
                result = self.run_batch(handler=lambda _: response(status=302, headers=headers), redirects=2)
                self.assertEqual(result.failures[0].acquisition.error_code, 'REDIRECT_ERROR')
                self.assertLessEqual(len(self.requests) - before, 3)

    def test_invalid_reference_never_downloaded(self) -> None:
        cases = [resolved(reference=RcpReference('EMA', 'PDF', 'https://evil.example/a.pdf', 'fr')),
                 resolved('invalid'), replace(resolved(), source_page_url='https://evil.example'),
                 resolved(reference=RcpReference('BDPM', 'PDF', bdpm_page_url('00000001'), None))]
        for item in cases:
            with self.subTest(item=item):
                result = self.run_batch([item])
                self.assertEqual(result.failures[0].acquisition.error_code, 'INVALID_REFERENCE')
        self.assertEqual(self.requests, [])

    def test_conflicting_resolution_preserves_references_and_context(self) -> None:
        item = replace(resolved(), status='UNRESOLVED', reason='CONFLICTING_EVIDENCE')
        self.assertEqual(self.run_batch([item]).failures, ())
        document = self.catalog.for_cis(item.cis, snapshot_id='first')[0]
        self.assertEqual(document.association.resolution_status, 'UNRESOLVED')
        self.assertEqual(document.association.resolution_reason, 'CONFLICTING_EVIDENCE')

    def test_no_references_explicit_in_result_without_download(self) -> None:
        item = replace(resolved(), references=(), status='NOT_AVAILABLE')
        result = self.run_batch([item])
        self.assertEqual(result.without_references, (item,))
        self.assertEqual(result.outcomes, ())
        self.assertEqual(self.requests, [])

    def test_report_sorted_and_http_configuration_bounded(self) -> None:
        other = RcpReference('EMA', 'PDF', EMA.replace('_fr.pdf', '_en.pdf'), 'en')
        result = self.run_batch([resolved(), resolved('00000002', other)])
        urls = [str(request.url) for request in self.requests]
        self.assertEqual([o.acquisition.source_url for o in result.outcomes], sorted(urls))
        for request in self.requests:
            self.assertEqual(request.headers['accept-encoding'], 'identity')
            self.assertEqual(request.extensions['timeout'], {'connect': 20.0, 'read': 20.0, 'write': 20.0, 'pool': 20.0})

    def test_raw_and_history_cannot_be_updated_or_deleted(self) -> None:
        self.run_batch()
        for table in ('bdpm_rcp_document_raw', 'bdpm_rcp_acquisition', 'bdpm_rcp_association'):
            for statement in (f'DELETE FROM {table}', f'UPDATE {table} SET rowid=rowid'):
                with self.subTest(statement=statement), closing(sqlite3.connect(self.database)) as connection, connection:
                    with self.assertRaisesRegex(sqlite3.IntegrityError, 'immutable'):
                        connection.execute(statement)

    def test_catalog_reads_and_misses_never_call_http(self) -> None:
        self.run_batch()
        with patch.object(httpx.Client, 'stream', side_effect=AssertionError('Network forbidden')):
            self.assertEqual(self.catalog.read(hashlib.sha256(PDF).hexdigest()), PDF)
            self.assertEqual(len(self.catalog.for_cis('00000001', snapshot_id='first')), 1)
            self.assertEqual(self.catalog.for_cis('missing', snapshot_id='first'), ())
            with self.assertRaises(KeyError):
                self.catalog.read('absent')

    def test_catalog_constructor_and_reads_do_not_create_database(self) -> None:
        path = self.root / 'absent.sqlite'
        catalog = RcpDocumentCatalog(path)
        with self.assertRaises(sqlite3.OperationalError):
            catalog.for_cis('00000001', snapshot_id='first')
        self.assertFalse(path.exists())

    def test_storage_failure_is_explicit_and_transaction_rolls_back_bytes(self) -> None:
        self.catalog.initialize('first')
        self.run_batch()
        acquisition = self.catalog.for_cis('00000001', snapshot_id='first')[0]
        newer = PDF + b'changed'
        with self.assertRaises(sqlite3.IntegrityError):
            self.catalog.record('absent', replace(acquisition.acquisition, sha256=hashlib.sha256(newer).hexdigest()),
                                (acquisition.association,), newer)
        self.assertEqual(self.count('bdpm_rcp_document_raw'), 1)

    def test_mixed_html_and_multilingual_pdf_references_all_retained(self) -> None:
        item = resolved()
        item = replace(item, references=(*item.references,
            RcpReference('BDPM', 'HTML', bdpm_page_url(item.cis), None),
            RcpReference('EMA', 'PDF', EMA.replace('_fr.pdf', '_de.pdf'), 'de')))
        result = self.run_batch([item], handler=lambda request:
            response(HTML, content_type='text/html; charset=windows-1252')
            if request.url.host == 'base-donnees-publique.medicaments.gouv.fr' else response())
        self.assertEqual(result.failures, ())
        documents = self.catalog.for_cis(item.cis, snapshot_id='first')
        self.assertEqual(len(documents), 3)
        self.assertEqual({d.association.language for d in documents}, {None, 'fr', 'de'})

    def test_partial_stream_failure_never_persists_partial_document(self) -> None:
        class BrokenStream(httpx.SyncByteStream):
            def __iter__(self) -> Iterator[bytes]:
                yield PDF[:10]
                raise httpx.ReadError('stream interrupted')
        result = self.run_batch(handler=lambda _: httpx.Response(200,
            headers={'content-type': 'application/pdf'}, stream=BrokenStream()))
        self.assertEqual(result.failures[0].acquisition.error_code, 'TRANSPORT_ERROR')
        self.assertEqual(self.count('bdpm_rcp_document_raw'), 0)
        self.assertEqual(self.count('bdpm_rcp_acquisition'), 1)

    def test_read_does_not_change_database_and_hash_mismatch_rejected(self) -> None:
        self.run_batch()
        before = self.database.read_bytes()
        document = self.catalog.for_cis('00000001', snapshot_id='first')[0]
        self.catalog.read(hashlib.sha256(PDF).hexdigest())
        self.assertEqual(self.database.read_bytes(), before)
        with self.assertRaisesRegex(ValueError, 'hash mismatch'):
            self.catalog.record('first', document.acquisition, (document.association,), b'changed')
        self.assertEqual(self.count('bdpm_rcp_acquisition'), 1)

    def test_naive_clock_rejected_before_download(self) -> None:
        with httpx.Client(transport=httpx.MockTransport(lambda _: response())) as client:
            ingester = RcpDocumentIngester(client, self.catalog, snapshot_id='first',
                clock=lambda: datetime(2026, 11, 3))
            with self.assertRaisesRegex(ValueError, 'timezone-aware'):
                ingester.ingest([resolved()])
        self.assertEqual(self.count('bdpm_rcp_acquisition'), 0)

    def test_configuration_validation(self) -> None:
        with httpx.Client(transport=httpx.MockTransport(lambda _: response())) as client:
            for timeout in (0.0, -1.0, float('inf'), float('nan')):
                with self.subTest(timeout=timeout), self.assertRaises(ValueError):
                    RcpDocumentIngester(client, self.catalog, snapshot_id='first', timeout=timeout)
            with self.assertRaises(ValueError):
                RcpDocumentIngester(client, self.catalog, snapshot_id='first', max_response_bytes=0)
            with self.assertRaises(ValueError):
                RcpDocumentIngester(client, self.catalog, snapshot_id='first', max_redirects=-1)


if __name__ == '__main__':
    unittest.main()
