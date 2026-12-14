"""Exhaustive corpus orchestration, using real components with mocked HTTP only."""

from collections import Counter
from contextlib import closing, redirect_stderr, redirect_stdout
from dataclasses import asdict, replace
from datetime import datetime, timezone
import base64
import gzip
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
from drug_data_sync.bdpm.cis_repository import BdpmCisRepository
from drug_data_sync.bdpm.importer import import_cis, import_compositions
from drug_data_sync.bdpm.rcp_batch import RcpBatchReport, run_rcp_batch
from drug_data_sync.bdpm.rcp_catalog import RcpDocumentCatalog
from drug_data_sync.bdpm.rcp_http import EmaHttpPolicy
from drug_data_sync.bdpm.rcp_ingestion import RcpDocumentIngester
from drug_data_sync.bdpm.rcp_resolver import RcpResolver, bdpm_page_url


PREFIX = 'https://www.ema.europa.eu/fr/documents/product-information/example-epar-product-information'
FR = PREFIX + '_fr.pdf'
DE = PREFIX + '_de.pdf'
EN = PREFIX + '_en.pdf'
UNKNOWN = PREFIX + '.pdf'
PDF = b'%PDF-1.7\noriginal raw bytes\x00\xff\n%%EOF\n'
HTML = (Path(__file__).parent / 'fixtures' / 'bdpm_rcp_normalization' / 'standard.html').read_text(
    encoding='utf-8').replace('<meta charset="utf-8">', '').encode('utf-8')
NOW = datetime(2026, 11, 3, 12, tzinfo=timezone.utc)


def html_response(content: bytes) -> httpx.Response:
    return httpx.Response(200, content=content, headers={'content-type': 'text/html; charset=utf-8'})


def medicine(cis: str, status: str = '') -> tuple[str, ...]:
    return (cis, ' nom sans importance ', 'forme quelconque', 'route quelconque',
            status, '', status, '', status, '', '', '')


class RcpBatchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(patch('drug_data_sync.bdpm.rcp_ingestion.DEFAULT_EMA_POLICY',
                                EmaHttpPolicy(minimum_interval=0)))
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.database = self.root / 'bdpm.sqlite'
        self.population = tuple(f'{number:08d}' for number in range(1, 11))
        statuses = ('archivé', 'retiré', 'abrogé', 'suspendu', 'non commercialisé',
                    'indisponible', 'actif', '', 'avertissement', 'historique')
        self.prepare('first', [medicine(cis, status) for cis, status in reversed(list(zip(self.population, statuses)))])
        self.prepare('second', [medicine('99999999')])
        self.catalog = RcpDocumentCatalog(self.database)
        self.requests: list[str] = []

    def prepare(self, snapshot: str, rows: list[tuple[str, ...]]) -> None:
        source = self.root / (snapshot + '.txt')
        source.write_bytes(''.join('\t'.join(row) + '\r\n' for row in (rows or [medicine('00000000')])).encode('cp1252'))
        import_cis(source, self.database, snapshot_id=snapshot)
        if not rows:
            # The importer rejects empty files; simulate an existing population with no rows.
            with closing(sqlite3.connect(self.database)) as connection, connection:
                connection.execute('DELETE FROM bdpm_cis_raw WHERE snapshot_id=?', (snapshot,))

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.requests.append(url)
        if request.url.host in ('ema.europa.eu', 'www.ema.europa.eu'):
            return httpx.Response(503) if url == EN else httpx.Response(200,
                content=PDF, headers={'content-type': 'application/pdf'})
        cis = request.url.path.split('/')[2]
        if cis == '00000001':
            return html_response(HTML)
        links = {'00000002': FR, '00000003': FR, '00000008': EN,
                 '00000009': DE, '00000010': UNKNOWN}
        if cis in links:
            return html_response(f'<a href="{links[cis]}">RCP</a>'.encode())
        if cis == '00000004':
            return html_response(b'<p>Le RCP est temporairement indisponible.</p>')
        if cis == '00000005':
            return html_response(b'<p>Ce medicament ne dispose pas de RCP.</p>')
        if cis == '00000007':
            raise httpx.ReadTimeout('explicit resolution timeout')
        return html_response(b'<html>Unrecognized official response</html>')

    def run_batch(self, *, snapshot: str = 'first', limit: int | None = None,
                  cis_ids: list[str] | None = None) -> RcpBatchReport:
        with httpx.Client(transport=httpx.MockTransport(self.handler)) as client:
            return run_rcp_batch(resolver=RcpResolver(client), ingester=RcpDocumentIngester(
                client, self.catalog, snapshot_id=snapshot, clock=lambda: NOW), limit=limit, cis_ids=cis_ids, monotonic=lambda: 0.0)

    def test_six_absence_pages_keep_evidence_in_report_without_document_acquisition(self) -> None:
        fixtures = Path(__file__).parent / 'fixtures' / 'bdpm_rcp_absence'
        rows = json.loads((fixtures / 'manifest.json').read_text())
        bodies = {row['cis']: gzip.decompress((fixtures / (row['cis'] + '.html.gz')).read_bytes())
                  for row in rows}
        self.prepare('absence', [medicine(cis) for cis in bodies])
        requests = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(str(request.url))
            return html_response(bodies[request.url.path.split('/')[2]])

        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            report = run_rcp_batch(resolver=RcpResolver(client), ingester=RcpDocumentIngester(
                client, self.catalog, snapshot_id='absence'))
        self.assertCountEqual(requests, [bdpm_page_url(cis) for cis in bodies])
        self.assertEqual(report.statistics.resolution_status_counts['NOT_AVAILABLE'], 6)
        self.assertEqual(report.statistics.resolution_status_counts['UNRESOLVED'], 0)
        self.assertEqual(report.statistics.ingestion_attempts, 0)
        self.assertEqual(report.ingestion.outcomes, ())
        self.assertEqual(report.ingestion.failures, ())
        self.assertEqual(len(report.ingestion.without_references), 6)
        self.assertEqual(self.catalog.inventory(snapshot_id='absence'), ())
        # Exercise the existing JSON persistence used by the CLI, including exact
        # original bytes; no descriptive fiche is inserted into the RCP catalog.
        path = self.root / 'absence-report.json'
        path.write_text(report.to_json(), encoding='utf-8')
        stored = json.loads(path.read_text(encoding='utf-8'))
        for result in stored['resolutions']:
            cis = result['cis']
            evidence = result['page_evidence']
            self.assertEqual(base64.b64decode(evidence['content_base64']), bodies[cis])
            self.assertEqual(evidence['raw_sha256'], hashlib.sha256(bodies[cis]).hexdigest())
            self.assertEqual(evidence['content_type'], 'text/html; charset=utf-8')
            self.assertIsNotNone(datetime.fromisoformat(evidence['retrieved_at']).utcoffset())
            self.assertEqual(result['http_status'], 200)
            self.assertEqual(result['response_url'], bdpm_page_url(cis))
            self.assertIsNone(result['error'])
            self.assertEqual(result['reason'], next(row['expected_reason'] for row in rows if row['cis'] == cis))

    def run_cli(self, options: list[str], *, defaults: bool = False,
                default_database: Path | None = None) -> tuple[int, str]:
        output = io.StringIO()
        client = httpx.Client(transport=httpx.MockTransport(self.handler))
        arguments = [] if defaults else [str(self.database), '--snapshot', 'first']
        with patch('sys.argv', ['bdpm', 'ingest-rcp', *arguments, '--ema-minimum-interval', '0', *options]), \
                patch('drug_data_sync.bdpm.__main__.DEFAULT_BDPM_DATABASE', default_database or self.database), \
                patch('drug_data_sync.bdpm.__main__.httpx.Client', return_value=client), redirect_stdout(output):
            return main(), output.getvalue()

    def count(self, table: str) -> int:
        with closing(sqlite3.connect(self.database)) as connection:
            return int(connection.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0])

    def test_complete_population_without_composition_rows_and_without_status_filters(self) -> None:
        self.assertEqual(self.count('bdpm_cis_compo_raw'), 0)
        # There is no dependency on either composition table, even its existence.
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute('DROP TABLE IF EXISTS bdpm_compositions')
            connection.execute('DROP TABLE bdpm_cis_compo_raw')
        report = self.run_batch()
        self.assertEqual(tuple(result.cis for result in report.resolutions), self.population)
        self.assertEqual(report.statistics.total_cis_processed, 10)
        self.assertNotIn(bdpm_page_url('99999999'), self.requests)
        candidates = BdpmCisRepository(self.database, snapshot_id='first').get_all().candidates
        self.assertIn('retiré', {c.authorization_status for c in candidates})
        self.assertIn('abrogé', {c.commercialization_status for c in candidates})
        self.assertIn('suspendu', {c.availability_status for c in candidates})
        self.assertEqual(self.requests[:10], [bdpm_page_url(cis) for cis in self.population])

    def test_indirect_coverage_and_shared_owner_statistics(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.split('/')[2] == '00000001':
                return html_response(HTML)
            return html_response(b"<p class='text-aip'>Ce medicament est mis sur le marche en France en tant qu'importation parallele du medicament <a href='/medicament/00000001/extrait'>Reference</a></p>")
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            report = run_rcp_batch(resolver=RcpResolver(client), ingester=RcpDocumentIngester(
                client, self.catalog, snapshot_id='first'), cis_ids=['00000001', '00000002', '00000003'])
        stats = report.statistics
        self.assertEqual((stats.direct_rcp_references, stats.indirect_rcp_references,
                          stats.indirect_generic_references, stats.indirect_imported_references), (1, 2, 0, 2))
        self.assertEqual(stats.cis_with_local_rcp, 3)
        self.assertEqual(stats.unique_stored_documents, 1)
        self.assertEqual(stats.ingestion_attempts, 1)

    def test_mixed_states_and_statistics_exactly(self) -> None:
        report = self.run_batch()
        self.assertEqual(asdict(report.statistics), {
            'total_cis_processed': 10,
            'resolution_status_counts': {'AVAILABLE': 6, 'TEMPORARILY_UNAVAILABLE': 1,
                                         'NOT_AVAILABLE': 1, 'NOT_APPLICABLE_HOMEOP': 0, 'UNRESOLVED': 2},
            'cis_with_references': 6, 'cis_without_references': 4,
            'total_rcp_references': 6, 'bdpm_html_references': 1, 'ema_pdf_references': 5,
            'ema_language_distribution': {'de': 1, 'en': 1, 'fr': 2, 'unknown': 1},
            'ingestion_attempts': 5, 'successful_acquisitions': 4, 'failed_acquisitions': 1,
            'cis_with_successful_acquisition_this_run': 5, 'unique_documents_acquired_this_run': 2,
            'references_sharing_request': 1, 'acquisitions_sharing_content': 2,
            'cis_with_local_rcp': 5, 'unique_stored_documents': 2,
            'total_raw_bytes': len(PDF) + len(HTML),
            'direct_rcp_references': 6, 'indirect_rcp_references': 0,
            'indirect_generic_references': 0, 'indirect_imported_references': 0,
            'unique_logical_documents_acquired_this_run': 2, 'unique_stored_logical_documents': 2,
            'normalization_failures': 0, 'cis_raw_associations_without_validated_fingerprint': 0,
            'http_200_responses': 4, 'validated_document_acquisitions': 4, 'cis_with_validated_local_rcp': 5,
            'bdpm_http': {'requests': 1, 'responses_429': 0, 'additional_attempts': 0,
                          'succeeded_after_retry': 0, 'exhausted_acquisitions': 0, 'retry_wait_seconds': 0.0},
            'ema_http': {'requests': 4, 'responses_429': 0, 'additional_attempts': 0,
                         'succeeded_after_retry': 0, 'exhausted_acquisitions': 0, 'retry_wait_seconds': 0.0},
            'elapsed_seconds': 0.0,
            'cache': {'hits': 0, 'misses': 0, 'downloads_avoided': 0},
        })
        timeout = report.resolutions[6]
        self.assertIsNotNone(timeout.error)
        if timeout.error is not None:
            self.assertEqual(timeout.error.code, 'TIMEOUT')
        self.assertEqual(report.ingestion.failures[0].acquisition.error_code, 'HTTP_ERROR')
        self.assertEqual(len(report.ingestion.without_references), 4)

    def test_shared_document_downloaded_once_all_cis_associated(self) -> None:
        self.run_batch()
        self.assertEqual(Counter(self.requests)[FR], 1)
        first = self.catalog.for_cis('00000002', snapshot_id='first')[0]
        second = self.catalog.for_cis('00000003', snapshot_id='first')[0]
        self.assertEqual(first.acquisition, second.acquisition)
        self.assertEqual(first.acquisition.sha256, hashlib.sha256(PDF).hexdigest())
        self.assertEqual(self.count('bdpm_rcp_document_raw'), 2)
        self.assertEqual(self.count('bdpm_rcp_association'), 6)

    def test_reference_without_success_does_not_count_as_local_coverage(self) -> None:
        report = self.run_batch()
        failed = report.resolutions[7]
        self.assertEqual(failed.status, 'AVAILABLE')
        self.assertEqual(len(failed.references), 1)
        self.assertEqual(self.catalog.for_cis(failed.cis, snapshot_id='first'), ())
        self.assertEqual(report.statistics.cis_with_references, 6)
        self.assertEqual(report.statistics.cis_with_local_rcp, 5)

    def test_individual_failures_do_not_lose_later_successes(self) -> None:
        report = self.run_batch()
        self.assertIsNotNone(report.resolutions[6].error)
        self.assertEqual(len(report.ingestion.failures), 1)
        self.assertEqual(len(self.catalog.for_cis('00000010', snapshot_id='first')), 1)
        self.assertEqual(self.catalog.read(hashlib.sha256(PDF).hexdigest()), PDF)
        self.assertEqual(self.count('bdpm_rcp_acquisition'), 5)

    def test_deterministic_processing_report_and_serialization(self) -> None:
        first = self.run_batch()
        requests = tuple(self.requests)
        self.requests.clear()
        second = self.run_batch()
        for host in ('www.ema.europa.eu', 'base-donnees-publique.medicaments.gouv.fr'):
            self.assertEqual([url for url in self.requests if httpx.URL(url).host == host],
                             [url for url in requests if httpx.URL(url).host == host])
        self.assertEqual(first, second)
        self.assertEqual(first.to_json(), second.to_json())
        self.assertEqual(json.loads(first.to_json())['statistics'], asdict(first.statistics))
        self.assertEqual(self.count('bdpm_rcp_document_raw'), 2)
        self.assertEqual(self.count('bdpm_rcp_acquisition'), 10)

    def test_retry_failed_download_and_resolver_failure(self) -> None:
        self.run_batch()
        old_handler = self.handler
        def recovered(request: httpx.Request) -> httpx.Response:
            if str(request.url) == EN:
                return httpx.Response(200, content=PDF, headers={'content-type': 'application/pdf'})
            if str(request.url) == bdpm_page_url('00000007'):
                return html_response(f'<a href="{FR}">RCP</a>'.encode())
            return old_handler(request)
        with patch.object(self, 'handler', side_effect=recovered):
            report = self.run_batch()
        self.assertEqual(report.statistics.failed_acquisitions, 0)
        self.assertEqual(report.statistics.cis_with_local_rcp, 7)
        self.assertEqual(self.count('bdpm_rcp_acquisition'), 10)
        history = self.catalog.for_cis('00000008', snapshot_id='first', include_failures=True)
        self.assertEqual(len(history), 2)
        self.assertEqual(history[0].acquisition.error_code, 'HTTP_ERROR')
        self.assertIsNotNone(history[1].acquisition.sha256)

    def test_changed_document_retains_old_versions_and_counts_unique_history(self) -> None:
        self.run_batch()
        newer = PDF.replace(b'original', b'new revision')
        old_handler = self.handler
        def changed(request: httpx.Request) -> httpx.Response:
            if request.url.host == 'www.ema.europa.eu' and str(request.url) != EN:
                return httpx.Response(200, content=newer, headers={'content-type': 'application/pdf'})
            return old_handler(request)
        with patch.object(self, 'handler', side_effect=changed):
            report = self.run_batch()
        self.assertEqual(report.statistics.unique_stored_documents, 3)
        self.assertEqual(report.statistics.total_raw_bytes, len(HTML) + len(PDF) + len(newer))
        self.assertEqual(report.statistics.unique_documents_acquired_this_run, 2)
        self.assertEqual(self.catalog.read(hashlib.sha256(PDF).hexdigest()), PDF)
        self.assertEqual(self.catalog.read(hashlib.sha256(newer).hexdigest()), newer)

    def test_failed_refresh_keeps_actual_local_coverage(self) -> None:
        self.run_batch()
        old_handler = self.handler
        seen: Counter[str] = Counter()
        def refresh_fails(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            seen[url] += 1
            if request.url.host == 'www.ema.europa.eu' or (url == bdpm_page_url('00000001') and seen[url] > 1):
                return httpx.Response(503)
            return old_handler(request)
        with patch.object(self, 'handler', side_effect=refresh_fails):
            report = self.run_batch()
        self.assertEqual(report.statistics.successful_acquisitions, 0)
        self.assertEqual(report.statistics.failed_acquisitions, 5)
        self.assertEqual(report.statistics.cis_with_successful_acquisition_this_run, 0)
        self.assertEqual(report.statistics.cis_with_local_rcp, 5)
        self.assertEqual(report.statistics.unique_stored_documents, 2)

    def test_interruption_during_download_keeps_completed_acquisition(self) -> None:
        from threading import Event
        persisted = Event()
        original_record = self.catalog.record
        def record(*args):
            acquisition_id = original_record(*args)
            if args[2][0].cis == '00000001':
                persisted.set()
            return acquisition_id
        old_handler = self.handler
        def interrupted(request: httpx.Request) -> httpx.Response:
            if request.url.host == 'www.ema.europa.eu':
                self.assertTrue(persisted.wait(3))
                raise KeyboardInterrupt()
            return old_handler(request)
        with patch.object(self.catalog, 'record', side_effect=record), \
                patch.object(self, 'handler', side_effect=interrupted), self.assertRaises(KeyboardInterrupt):
            self.run_batch()
        self.assertEqual(self.catalog.read(hashlib.sha256(HTML).hexdigest()), HTML)
        previous_acquisitions = self.count('bdpm_rcp_acquisition')
        self.assertGreaterEqual(previous_acquisitions, 1)
        self.assertEqual(len(self.catalog.for_cis('00000001', snapshot_id='first')), 1)
        report = self.run_batch()
        self.assertEqual(report.statistics.cis_with_local_rcp, 5)
        self.assertEqual(self.count('bdpm_rcp_acquisition'), previous_acquisitions + 5)

    def test_interruption_during_resolution_preserves_older_acquisitions(self) -> None:
        self.run_batch()
        with patch.object(self, 'handler', side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.run_batch()
        self.assertEqual(self.count('bdpm_rcp_acquisition'), 5)
        self.assertEqual(self.catalog.read(hashlib.sha256(PDF).hexdigest()), PDF)

    def test_homeopathic_status_counted_without_acquisition(self) -> None:
        from test_bdpm_rcp_resolver import HOMEOPATHIC_PAGE
        with patch.object(self, 'handler', return_value=html_response(HOMEOPATHIC_PAGE.encode('utf-8'))):
            report = self.run_batch(cis_ids=['00000001'])
        self.assertEqual(report.statistics.resolution_status_counts, {
            'AVAILABLE': 0, 'TEMPORARILY_UNAVAILABLE': 0, 'NOT_AVAILABLE': 0,
            'NOT_APPLICABLE_HOMEOP': 1, 'UNRESOLVED': 0})
        self.assertEqual(report.statistics.ingestion_attempts, 0)
        self.assertEqual(report.statistics.cis_without_references, 1)
        self.assertEqual(report.ingestion.without_references, report.resolutions)
        result = json.loads(report.to_json())['resolutions'][0]
        self.assertEqual(result['status'], 'NOT_APPLICABLE_HOMEOP')
        self.assertEqual(result['reason'], 'HOMEOPATHIC_COMMON_NAME_NO_RCP')
        self.assertEqual(result['references'], [])

    def test_logical_history_deduplicates_technical_and_drug_info_changes(self) -> None:
        variants = [HTML, HTML,
                    HTML.replace(b'alpha', b'beta'),
                    HTML.replace(b'Identification et informations administratives.', b'Other identification metadata.'),
                    HTML.replace('Information réglementaire'.encode(), 'Nouvelle information réglementaire'.encode(), 1),
                    HTML.replace('Information de la notice'.encode(), 'Nouvelle information de la notice'.encode(), 1)]
        for body, raw_count, logical_count in zip(variants, [1, 1, 2, 3, 4, 5], [1, 1, 1, 1, 2, 3]):
            with self.subTest(raw=raw_count, logical=logical_count), patch.object(
                    self, 'handler', return_value=html_response(body)):
                report = self.run_batch(cis_ids=['00000001'])
            self.assertEqual(report.statistics.unique_stored_documents, raw_count)
            self.assertEqual(report.statistics.unique_stored_logical_documents, logical_count)
            self.assertEqual(report.statistics.unique_logical_documents_acquired_this_run, 1)
            self.assertEqual(report.statistics.normalization_failures, 0)
            self.assertEqual(report.statistics.cis_raw_associations_without_validated_fingerprint, 0)
            self.assertEqual(report.statistics.cis_with_local_rcp, 1)

    def test_logical_contract_versions_are_not_silently_combined(self) -> None:
        first = self.run_batch(cis_ids=['00000001'])
        outcome = first.ingestion.outcomes[0]
        self.catalog.record('first', replace(outcome.acquisition, normalization_version='another-contract'),
                            outcome.associations, HTML)
        report = self.run_batch(cis_ids=['00000001'])
        self.assertEqual(report.statistics.unique_stored_documents, 1)
        self.assertEqual(report.statistics.unique_stored_logical_documents, 2)
        self.assertEqual(report.statistics.unique_logical_documents_acquired_this_run, 1)

    def test_normalization_failure_is_not_a_download_or_availability_failure(self) -> None:
        body = HTML.replace(b'id="tabpanel-notice-panel"', b'id="missing-notice"')
        with patch.object(self, 'handler', return_value=html_response(body)):
            report = self.run_batch(cis_ids=['00000001'])
        self.assertEqual(report.resolutions[0].status, 'AVAILABLE')
        self.assertEqual(report.statistics.successful_acquisitions, 1)
        self.assertEqual(report.statistics.failed_acquisitions, 0)
        self.assertEqual(report.statistics.unique_stored_documents, 1)
        self.assertEqual(report.statistics.unique_stored_logical_documents, 0)
        self.assertEqual(report.statistics.normalization_failures, 1)
        self.assertEqual(report.statistics.http_200_responses, 1)
        self.assertEqual(report.statistics.validated_document_acquisitions, 0)
        self.assertEqual(report.statistics.cis_with_validated_local_rcp, 0)
        self.assertEqual(report.statistics.cis_raw_associations_without_validated_fingerprint, 1)
        self.assertEqual(len(report.ingestion.normalization_failures), 1)

    def test_http_200_does_not_imply_successful_raw_or_validated_document(self) -> None:
        original = self.handler
        def invalid_pdf(request: httpx.Request) -> httpx.Response:
            if request.url.host == 'www.ema.europa.eu':
                return httpx.Response(200, content=b'not a PDF', headers={'content-type': 'application/pdf'})
            return original(request)
        with patch.object(self, 'handler', side_effect=invalid_pdf):
            report = self.run_batch(cis_ids=['00000002'])
        self.assertEqual(report.statistics.http_200_responses, 1)
        self.assertEqual(report.statistics.successful_acquisitions, 0)
        self.assertEqual(report.statistics.failed_acquisitions, 1)
        self.assertEqual(report.statistics.validated_document_acquisitions, 0)
        self.assertEqual(report.statistics.unique_stored_documents, 0)
        self.assertEqual(report.statistics.cis_with_validated_local_rcp, 0)

    def test_shared_raw_validated_coverage_and_contract_cardinality(self) -> None:
        with patch.object(self, 'handler', return_value=html_response(HTML)):
            first = self.run_batch(cis_ids=['00000001', '00000002'])
            outcome = first.ingestion.outcomes[0]
            self.catalog.record('first', replace(outcome.acquisition, normalization_version='another-contract'),
                                outcome.associations, HTML)
            self.catalog.record('first', replace(outcome.acquisition, normalized_sha256=None,
                normalization_version='failed-contract', normalization_error='Invalid normalization'),
                outcome.associations, HTML)
            report = self.run_batch(cis_ids=['00000001', '00000002'])
        self.assertEqual(len(self.catalog.inventory(snapshot_id='first')), 2)
        self.assertEqual(report.statistics.unique_stored_documents, 1)
        self.assertEqual(report.statistics.unique_stored_logical_documents, 2)
        self.assertEqual(report.statistics.total_raw_bytes, len(HTML))
        self.assertEqual(report.statistics.successful_acquisitions, 2)
        self.assertEqual(report.statistics.validated_document_acquisitions, 2)
        self.assertEqual(report.statistics.unique_documents_acquired_this_run, 1)
        self.assertEqual(report.statistics.unique_logical_documents_acquired_this_run, 1)
        self.assertEqual(report.statistics.cis_with_validated_local_rcp, 2)
        self.assertEqual(report.statistics.cis_raw_associations_without_validated_fingerprint, 0)
        self.assertEqual(report.statistics.normalization_failures, 0)

    def test_legacy_raw_validation_is_unknown_and_scoped_to_selected_cis(self) -> None:
        first = self.run_batch(cis_ids=['00000001'])
        outcome = first.ingestion.outcomes[0]
        legacy = replace(outcome.acquisition, normalized_sha256=None, normalization_version=None)
        association = replace(outcome.associations[0], cis='00000002',
                              source_page_url=bdpm_page_url('00000002'),
                              relation_type='GENERIC_REFERENCE', resolution_method='GENERIC_GROUP',
                              generic_group_id='1785')
        self.catalog.record('first', legacy, (association,), HTML)
        with patch.object(self, 'handler', return_value=httpx.Response(503)):
            report = self.run_batch(cis_ids=['00000002'])
        self.assertEqual(report.statistics.unique_stored_documents, 1)
        self.assertEqual(report.statistics.cis_with_local_rcp, 1)
        self.assertEqual(report.statistics.cis_with_validated_local_rcp, 0)
        self.assertEqual(report.statistics.unique_stored_logical_documents, 0)
        self.assertEqual(report.statistics.cis_raw_associations_without_validated_fingerprint, 1)
        self.assertEqual(report.statistics.ingestion_attempts, 0)
        self.assertEqual(len(self.catalog.for_cis('00000002', snapshot_id='first')), 1)
        self.assertEqual(self.catalog.for_cis('00000002', snapshot_id='first', validated_only=True), ())
        self.assertEqual(len(self.catalog.for_cis('00000001', snapshot_id='first', validated_only=True)), 1)

    def test_shared_raw_validation_preserves_cis_and_snapshot_dimensions(self) -> None:
        first = self.run_batch(cis_ids=['00000001'])
        outcome = first.ingestion.outcomes[0]
        association = replace(outcome.associations[0], cis='00000002',
                              source_page_url=bdpm_page_url('00000002'))
        legacy = replace(outcome.acquisition, normalized_sha256=None, normalization_version=None)
        self.catalog.record('first', legacy, (association,), HTML)
        self.prepare('isolated', [medicine('00000002')])
        self.catalog.initialize('isolated')
        self.catalog.record('isolated', outcome.acquisition, (association,), HTML)
        with patch.object(self, 'handler', return_value=httpx.Response(503)):
            for selected, validated in [(['00000001', '00000002'], 1), (['00000002'], 0)]:
                with self.subTest(selected=selected):
                    report = self.run_batch(cis_ids=selected)
                    self.assertEqual(report.statistics.cis_raw_associations_without_validated_fingerprint, 1)
                    self.assertEqual(report.statistics.cis_with_validated_local_rcp, validated)
                    self.assertEqual(report.statistics.unique_stored_documents, 1)
                    self.assertEqual(report.statistics.unique_stored_logical_documents, validated)
                    statistics = json.loads(report.to_json())['statistics']
                    self.assertIn('cis_raw_associations_without_validated_fingerprint', statistics)
                    self.assertNotIn('raw_documents_without_normalized_fingerprint', statistics)
            isolated = self.run_batch(snapshot='isolated', cis_ids=['00000002'])
            selected_a = self.run_batch(cis_ids=['00000001'])
        for report in (isolated, selected_a):
            self.assertEqual(report.statistics.cis_raw_associations_without_validated_fingerprint, 0)
            self.assertEqual(report.statistics.cis_with_validated_local_rcp, 1)

    def test_one_cis_with_validated_and_unvalidated_distinct_raw_documents(self) -> None:
        self.run_batch(cis_ids=['00000001'])
        body = HTML.replace(b'id="tabpanel-notice-panel"', b'id="missing-notice"')
        with patch.object(self, 'handler', return_value=html_response(body)):
            report = self.run_batch(cis_ids=['00000001'])
        self.assertEqual(report.statistics.cis_raw_associations_without_validated_fingerprint, 1)
        self.assertEqual(report.statistics.cis_with_validated_local_rcp, 1)
        self.assertEqual(report.statistics.unique_stored_documents, 2)
        self.assertEqual(report.statistics.unique_stored_logical_documents, 1)
        self.assertEqual(report.statistics.total_raw_bytes, len(HTML) + len(body))

    def test_empty_imported_cis_snapshot(self) -> None:
        self.prepare('empty', [])
        report = self.run_batch(snapshot='empty')
        self.assertEqual(report.resolutions, ())
        self.assertEqual(report.ingestion.outcomes, ())
        self.assertEqual(report.statistics.total_cis_processed, 0)
        self.assertEqual(report.statistics.resolution_status_counts, {
            'AVAILABLE': 0, 'TEMPORARILY_UNAVAILABLE': 0, 'NOT_AVAILABLE': 0, 'NOT_APPLICABLE_HOMEOP': 0, 'UNRESOLVED': 0})
        self.assertEqual(report.statistics.ema_language_distribution, {'unknown': 0})
        self.assertEqual(report.statistics.total_raw_bytes, 0)
        self.assertEqual(self.requests, [])

    def test_unknown_blank_and_composition_only_snapshot_before_network(self) -> None:
        source = self.root / 'CIS_COMPO_bdpm.txt'
        source.write_bytes(b'00000001\tforme\t1\tsubstance\t1 mg\tmg\tSA\t1\r\n')
        import_compositions(source, self.database, snapshot_id='composition-only')
        for snapshot in ('missing', '', 'composition-only'):
            with self.subTest(snapshot=snapshot), self.assertRaises(ValueError):
                self.run_batch(snapshot=snapshot)
        self.assertEqual(self.requests, [])

    def test_explicit_other_snapshot_and_catalog_inventory_isolation(self) -> None:
        self.run_batch()
        report = self.run_batch(snapshot='second')
        self.assertEqual(tuple(r.cis for r in report.resolutions), ('99999999',))
        self.assertEqual(report.statistics.cis_with_local_rcp, 0)
        self.assertEqual(report.statistics.unique_stored_documents, 0)
        self.assertEqual(self.catalog.inventory(snapshot_id='second'), ())

    def test_local_repository_and_catalog_reads_never_access_network(self) -> None:
        self.run_batch()
        before = self.database.read_bytes()
        with patch.object(httpx.Client, 'send', side_effect=AssertionError('No runtime HTTP')):
            lookup = BdpmCisRepository(self.database, snapshot_id='first').get_all()
            self.assertEqual(len(lookup.candidates), 10)
            self.assertEqual(len(self.catalog.inventory(snapshot_id='first')), 5)
            self.assertEqual(len(self.catalog.for_cis('00000002', snapshot_id='first')), 1)
            self.assertEqual(self.catalog.for_cis('absent', snapshot_id='first'), ())
            self.assertEqual(self.catalog.read(hashlib.sha256(PDF).hexdigest()), PDF)
            with self.assertRaises(KeyError):
                self.catalog.read('absent')
        self.assertEqual(self.database.read_bytes(), before)

    def test_catalog_constructor_and_inventory_do_not_create_missing_database(self) -> None:
        path = self.root / 'missing.sqlite'
        with self.assertRaises(sqlite3.OperationalError):
            RcpDocumentCatalog(path).inventory(snapshot_id='first')
        self.assertFalse(path.exists())

    def test_cli_outputs_complete_json_and_nonzero_for_technical_failures(self) -> None:
        output = io.StringIO()
        client = httpx.Client(transport=httpx.MockTransport(self.handler))
        with patch('sys.argv', ['bdpm', 'ingest-rcp', str(self.database), '--snapshot', 'first', '--ema-minimum-interval', '0']), \
                patch('drug_data_sync.bdpm.__main__.httpx.Client', return_value=client), redirect_stdout(output):
            code = main()
        self.assertEqual(code, 1)
        report = json.loads(output.getvalue())
        self.assertEqual(report['statistics']['total_cis_processed'], 10)
        self.assertEqual(len(report['resolutions']), 10)
        self.assertEqual(len(report['ingestion']['outcomes']), 5)

    def test_cli_passes_ema_policy_configuration(self) -> None:
        with patch('drug_data_sync.bdpm.__main__.EmaHttpPolicy', wraps=EmaHttpPolicy) as policy:
            code, _ = self.run_cli(['--limit', '1', '--ema-minimum-interval', '2',
                                    '--ema-fallback-delay', '7', '--ema-max-attempts', '2',
                                    '--ema-retry-status', '503'])
        self.assertEqual(code, 0)
        policy.assert_called_once_with(minimum_interval=2, fallback_delay=7,
                                       max_attempts=2, retry_status=503, max_concurrency=5, max_backoff=300.0)

    def test_invalid_ema_configuration_fails_before_http(self) -> None:
        for option, value in [('--ema-minimum-interval', '-1'), ('--ema-fallback-delay', 'nan'),
                              ('--ema-max-attempts', '0'), ('--ema-retry-status', '200'),
                              ('--ema-workers', '0'), ('--queue-capacity', '0'), ('--ema-max-backoff', '-1')]:
            with self.subTest(option=option), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                self.run_cli([option, value])
        self.assertEqual(self.requests, [])

    def test_cli_empty_batch_success_and_optional_snapshot(self) -> None:
        self.prepare('empty', [])
        with patch('sys.argv', ['bdpm', 'ingest-rcp', str(self.database), '--snapshot', 'empty']), redirect_stdout(io.StringIO()):
            self.assertEqual(main(), 0)
        code, output = self.run_cli([], defaults=True)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output)['snapshot_id'], 'empty')
        self.assertEqual(self.requests, [])

    def test_default_cli_selection_remains_exhaustive(self) -> None:
        _, output = self.run_cli([])
        report = json.loads(output)
        self.assertEqual(report['selection'], {
            'mode': 'EXHAUSTIVE', 'limit': None, 'selected_cis': list(self.population)})
        self.assertEqual(report['statistics']['total_cis_processed'], 10)
        self.assertEqual(self.requests[:10], [bdpm_page_url(cis) for cis in self.population])

    def test_limit_one_cli_only_requests_first_cis(self) -> None:
        code, output = self.run_cli(['--limit', '1'])
        self.assertEqual(code, 0)
        report = json.loads(output)
        self.assertEqual(report['selection'], {
            'mode': 'LIMITED', 'limit': 1, 'selected_cis': ['00000001']})
        self.assertEqual(report['statistics']['total_cis_processed'], 1)
        self.assertEqual(report['statistics']['cis_with_local_rcp'], 1)
        self.assertEqual(self.requests, [bdpm_page_url('00000001')] * 2)

    def test_limit_n_uses_deterministic_cis_order_and_bounds_requests(self) -> None:
        report = self.run_batch(limit=3)
        self.assertEqual(report.selection.selected_cis, self.population[:3])
        self.assertEqual(tuple(r.cis for r in report.resolutions), self.population[:3])
        self.assertEqual(report.statistics.total_cis_processed, 3)
        self.assertEqual(self.requests[:3], [bdpm_page_url(cis) for cis in self.population[:3]])
        self.assertEqual(Counter(self.requests[3:]), Counter([bdpm_page_url('00000001'), FR]))

    def test_limit_greater_than_population_keeps_requested_limit_in_report(self) -> None:
        report = self.run_batch(limit=50)
        self.assertEqual(report.selection.mode, 'LIMITED')
        self.assertEqual(report.selection.limit, 50)
        self.assertEqual(report.selection.selected_cis, self.population)
        self.assertEqual(report.statistics.total_cis_processed, 10)

    def test_invalid_limits_fail_before_http(self) -> None:
        for limit in (0, -1):
            with self.subTest(limit=limit):
                with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised:
                    self.run_cli(['--limit', str(limit)])
                self.assertEqual(raised.exception.code, 1)
                with self.assertRaisesRegex(ValueError, 'greater than zero'):
                    self.run_batch(limit=limit)
        self.assertEqual(self.requests, [])

    def test_repeated_explicit_cis_are_deduplicated_and_sorted(self) -> None:
        code, output = self.run_cli(['--cis', '00000003', '--cis', '00000002', '--cis', '00000003'])
        self.assertEqual(code, 0)
        report = json.loads(output)
        self.assertEqual(report['selection'], {
            'mode': 'EXPLICIT_CIS', 'limit': None, 'selected_cis': ['00000002', '00000003']})
        self.assertEqual(report['statistics']['total_cis_processed'], 2)
        self.assertEqual(report['statistics']['total_rcp_references'], 2)
        self.assertEqual(report['statistics']['ingestion_attempts'], 1)
        self.assertEqual(self.requests, [bdpm_page_url('00000002'), bdpm_page_url('00000003'), FR])

    def test_multiple_explicit_cis_only_resolve_selected_population(self) -> None:
        _, output = self.run_cli(['--cis', '00000010', '--cis', '00000001', '--cis', '00000004'])
        report = json.loads(output)
        selected = ('00000001', '00000004', '00000010')
        self.assertEqual(tuple(r['cis'] for r in report['resolutions']), selected)
        self.assertEqual(report['statistics']['total_cis_processed'], 3)
        self.assertEqual(self.requests[:3], [bdpm_page_url(cis) for cis in selected])
        self.assertEqual(Counter(self.requests[3:]), Counter([bdpm_page_url('00000001'), UNKNOWN]))

    def test_unknown_cis_and_other_snapshot_cis_fail_entire_selection_before_http(self) -> None:
        for requested in (['99999999'], ['00000001', '11111111']):
            with self.subTest(requested=requested):
                options = [argument for cis in requested for argument in ('--cis', cis)]
                error = io.StringIO()
                with redirect_stderr(error), self.assertRaises(SystemExit) as raised:
                    self.run_cli(options)
                self.assertEqual(raised.exception.code, 1)
                self.assertIn('not present in snapshot', error.getvalue())
                with self.assertRaisesRegex(ValueError, 'not present in snapshot'):
                    self.run_batch(cis_ids=requested)
        self.assertEqual(self.requests, [])

    def test_explicit_cis_repository_validation_preserves_exact_strings(self) -> None:
        with self.assertRaisesRegex(ValueError, 'nonblank'):
            self.run_batch(cis_ids=[''])
        # No trimming or numeric conversion: only exact snapshot identifiers match.
        for cis in (' 00000001 ', '1'):
            with self.subTest(cis=cis), self.assertRaisesRegex(ValueError, 'not present in snapshot'):
                self.run_batch(cis_ids=[cis])
        self.assertEqual(self.requests, [])

    def test_combined_controls_rejected_by_cli_and_api(self) -> None:
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised:
            self.run_cli(['--limit', '1', '--cis', '00000001'])
        self.assertEqual(raised.exception.code, 2)
        with self.assertRaisesRegex(ValueError, 'not both'):
            self.run_batch(limit=1, cis_ids=['00000001'])
        self.assertEqual(self.requests, [])

    def test_smoke_controls_do_not_require_composition_tables(self) -> None:
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute('DROP TABLE IF EXISTS bdpm_compositions')
            connection.execute('DROP TABLE bdpm_cis_compo_raw')
        self.assertEqual(self.run_batch(limit=1).statistics.total_cis_processed, 1)
        self.assertEqual(self.run_batch(cis_ids=['00000002']).statistics.total_cis_processed, 1)

    def test_smoke_report_metrics_scope_selected_cis_and_retained_local_history(self) -> None:
        self.run_batch()
        report = self.run_batch(limit=1)
        self.assertEqual(report.statistics.total_cis_processed, 1)
        self.assertEqual(report.statistics.cis_with_local_rcp, 1)
        self.assertEqual(report.statistics.unique_stored_documents, 1)
        self.assertEqual(report.statistics.total_raw_bytes, len(HTML))
        # Previous versions/acquisitions for other CIS remain stored but outside this report's population.
        self.assertEqual(self.count('bdpm_rcp_document_raw'), 2)
        self.assertEqual(len(self.catalog.for_cis('00000002', snapshot_id='first')), 1)
        self.assertEqual(json.loads(report.to_json())['selection']['selected_cis'], ['00000001'])

    def test_cli_defaults_use_latest_cis_snapshot_creation_time_not_id(self) -> None:
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("UPDATE bdpm_snapshot SET created_at='2026-11-03T12:00:00Z' WHERE id='first'")
            connection.execute("UPDATE bdpm_snapshot SET created_at='2025-01-01T00:00:00Z' WHERE id='second'")
        _, output = self.run_cli(['--limit', '1'], defaults=True)
        report = json.loads(output)
        self.assertEqual(report['snapshot_id'], 'first')
        self.assertEqual(report['selection']['selected_cis'], ['00000001'])
        self.assertEqual(self.requests, [bdpm_page_url('00000001')] * 2)

    def test_cli_latest_ignores_newer_composition_only_snapshot(self) -> None:
        source = self.root / 'CIS_COMPO_bdpm.txt'
        source.write_bytes(b'00000001\tforme\t1\tsubstance\t1 mg\tmg\tSA\t1\r\n')
        import_compositions(source, self.database, snapshot_id='newer-compositions')
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("UPDATE bdpm_snapshot SET created_at='2099-01-01T00:00:00Z' WHERE id='newer-compositions'")
            connection.execute("UPDATE bdpm_snapshot SET created_at='2026-11-03T12:30:00+02:00' WHERE id='first'")
            connection.execute("UPDATE bdpm_snapshot SET created_at='2026-11-03T11:00:00+00:00' WHERE id='second'")
        _, output = self.run_cli(['--limit', '1'], defaults=True)
        self.assertEqual(json.loads(output)['snapshot_id'], 'second')
        self.assertEqual(self.requests, [bdpm_page_url('99999999')])

    def test_cli_latest_snapshot_tie_is_deterministic(self) -> None:
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("UPDATE bdpm_snapshot SET created_at='2026-11-03T00:00:00Z'")
        _, output = self.run_cli(['--limit', '1'], defaults=True)
        self.assertEqual(json.loads(output)['snapshot_id'], 'second')

    def test_cli_historical_override_keeps_snapshot_explicit_in_report(self) -> None:
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("UPDATE bdpm_snapshot SET created_at='2099-01-01T00:00:00Z' WHERE id='second'")
        _, output = self.run_cli(['--snapshot', 'first', '--cis', '00000002'], defaults=True)
        report = json.loads(output)
        self.assertEqual(report['snapshot_id'], 'first')
        self.assertEqual(report['selection']['selected_cis'], ['00000002'])
        self.assertEqual(self.requests, [bdpm_page_url('00000002'), FR])

    def test_cli_missing_default_database_fails_clearly_without_creating_it(self) -> None:
        missing = self.root / 'absent.sqlite'
        error = io.StringIO()
        with redirect_stderr(error), self.assertRaises(SystemExit) as raised:
            self.run_cli(['--limit', '1'], defaults=True, default_database=missing)
        self.assertEqual(raised.exception.code, 1)
        self.assertIn('BDPM database does not exist', error.getvalue())
        self.assertFalse(missing.exists())
        self.assertEqual(self.requests, [])

    def test_cli_no_cis_provenance_fails_before_http(self) -> None:
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("DELETE FROM bdpm_snapshot_source WHERE source_file='CIS_bdpm.txt'")
        error = io.StringIO()
        with redirect_stderr(error), self.assertRaises(SystemExit) as raised:
            self.run_cli(['--limit', '1'], defaults=True)
        self.assertEqual(raised.exception.code, 1)
        self.assertIn('No BDPM snapshot containing imported CIS_bdpm.txt', error.getvalue())
        self.assertEqual(self.requests, [])


if __name__ == '__main__':
    unittest.main()
