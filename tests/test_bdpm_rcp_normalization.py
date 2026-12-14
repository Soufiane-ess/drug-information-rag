"""Deterministic panel normalization and immutable acquisition provenance, offline."""
from contextlib import closing
from dataclasses import replace
import gzip
import hashlib
import json
from pathlib import Path
import sqlite3
import unittest
from unittest.mock import patch

from bs4 import BeautifulSoup

from drug_data_sync.bdpm.rcp_normalization import (
    BDPM_HTML_NORMALIZATION_VERSION, RcpNormalizationError, normalize_bdpm_html,
)
from drug_data_sync.bdpm.rcp_resolver import RcpReference, bdpm_page_url
import test_bdpm_rcp_ingestion as ingestion_tests

FIXTURES = Path(__file__).parent / 'fixtures' / 'bdpm_rcp_normalization'
HTML = (FIXTURES / 'standard.html').read_text(encoding='utf-8')


def fingerprint(html: str) -> str:
    return normalize_bdpm_html(html.encode('utf-8'))


class HtmlNormalizationTests(unittest.TestCase):
    def test_versioned_deterministic_contract(self):
        self.assertEqual(fingerprint(HTML),
                         '0eb8d181dd268b48749021c01b3da29d84f9de599a56e6b2edce0f3582c659a0')
        with patch('drug_data_sync.bdpm.rcp_normalization.BDPM_HTML_NORMALIZATION_VERSION', 'next-contract'):
            self.assertNotEqual(fingerprint(HTML), '0eb8d181dd268b48749021c01b3da29d84f9de599a56e6b2edce0f3582c659a0')

    def test_outside_technical_and_drug_information_changes_are_ignored(self):
        baseline = fingerprint(HTML)
        for changed in [HTML.replace('alpha', 'beta'),
                        HTML.replace('Identification et informations administratives.', 'Nouveau prix, remboursement et composition.'),
                        HTML.replace('<div id="tabpanel-fiche-info-panel">Identification et informations administratives.</div>', '')]:
            with self.subTest(changed=changed[-100:]):
                self.assertEqual(fingerprint(changed), baseline)

    def test_rcp_leaflet_and_medical_structure_changes_remain_distinct(self):
        baseline = fingerprint(HTML)
        for changed in [HTML.replace('Information réglementaire', 'Modification réglementaire', 1),
                        HTML.replace('Information de la notice', 'Modification de la notice', 1),
                        HTML.replace('</h1>', '</h1><table><tr><td rowspan="2">Donnée</td></tr></table>'),
                        HTML.replace('</h1>', '</h1><ul><li>Premier</li><li>Second</li></ul>'),
                        HTML.replace('</h1>', '</h1><a href="/reference">Source</a>'),
                        HTML.replace('</h1>', '</h1><img src="/images/schema.png" alt="Schéma">'),
                        HTML.replace('Information réglementaire', 'Information\n réglementaire', 1)]:
            with self.subTest(changed=changed[-100:]):
                self.assertNotEqual(fingerprint(changed), baseline)
        with_image = HTML.replace('</h1>', '</h1><img src="/a.png" alt="Schéma">')
        self.assertNotEqual(fingerprint(with_image), fingerprint(with_image.replace('/a.png', '/b.png')))
        with_table = HTML.replace('</h1>', '</h1><table><tr><td rowspan="2">Donnée</td></tr></table>')
        self.assertNotEqual(fingerprint(with_table), fingerprint(with_table.replace('rowspan="2"', 'rowspan="3"')))

    def test_invalid_structure_and_incomplete_content_fail_explicitly(self):
        original = BeautifulSoup(HTML, 'html5lib')
        for selector in ['main#content', '#tabpanel-rcp-panel', '#tabpanel-notice-panel']:
            soup = BeautifulSoup(HTML, 'html5lib')
            soup.select_one(selector).decompose()
            with self.subTest(missing=selector), self.assertRaises(RcpNormalizationError):
                fingerprint(str(soup))
        for selector in ['main#content', '#tabpanel-rcp-panel', '#tabpanel-notice-panel']:
            soup = BeautifulSoup(HTML, 'html5lib')
            soup.body.append(BeautifulSoup(str(original.select_one(selector)), 'html.parser'))
            with self.subTest(duplicate=selector), self.assertRaises(RcpNormalizationError):
                fingerprint(str(soup))
        soup = BeautifulSoup(HTML, 'html5lib')
        soup.select_one('#tabpanel-rcp-panel').append(soup.select_one('#tabpanel-notice-panel').extract())
        with self.assertRaisesRegex(RcpNormalizationError, 'nested'):
            fingerprint(str(soup))
        soup = BeautifulSoup(HTML, 'html5lib')
        soup.body.append(soup.select_one('#tabpanel-notice-panel').extract())
        with self.assertRaisesRegex(RcpNormalizationError, 'outside main'):
            fingerprint(str(soup))
        for selector in ['#tabpanel-rcp-panel', '#tabpanel-notice-panel']:
            for content in ['', 'En cours de publication.', '<nav>' + str(original.select_one(selector)) + '</nav>',
                            '<!-- ' + original.select_one(selector).get_text(' ', strip=True) + ' -->']:
                soup = BeautifulSoup(HTML, 'html5lib')
                panel = soup.select_one(selector)
                panel.clear()
                # Navigation-only fixture must not add a duplicate target ID.
                panel.append(BeautifulSoup(content.replace('id="tabpanel-', 'data-old-id="tabpanel-'), 'html.parser'))
                with self.subTest(selector=selector, content=content[:30]), self.assertRaises(RcpNormalizationError):
                    fingerprint(str(soup))

    def test_synthetic_section_variants_preserve_original_medical_panels(self):
        expected = {
            '61051162': ('4.2. P osologie', '4.3. Contre - indications',
                         '4.4. M ises en garde', '5. PROPRIETES PHARMACOLOGIQUES',
                         '6. DONNEES PHARMACEUTIQUES'),
            '60578852': ('COMMENT RECEVOIR', 'EFFETS INDESIRABLES',
                         'COMMENT CONSERVER', 'Iodure'),
        }
        for row in json.loads((FIXTURES / 'section_variants_manifest.json').read_text()):
            with self.subTest(cis=row['cis']):
                raw = gzip.decompress((FIXTURES / (row['cis'] + '.html.gz')).read_bytes())
                self.assertEqual(hashlib.sha256(raw).hexdigest(), row['raw_sha256'])
                soup = BeautifulSoup(raw.decode('utf-8'), 'html5lib')
                digest = normalize_bdpm_html(raw)
                # Reconstruct the fingerprint independently from untouched parsed
                # panels: recognition must not rewrite medical text or markup.
                h = hashlib.sha256()
                h.update(b'BDPM_HTML_NORMALIZATION\0')
                h.update(BDPM_HTML_NORMALIZATION_VERSION.encode('ascii') + b'\0')
                texts = []
                for panel_id in ('tabpanel-rcp-panel', 'tabpanel-notice-panel'):
                    panel = soup.find(id=panel_id)
                    texts.append(panel.get_text(' ', strip=True))
                    for value in (panel_id.encode('ascii'), panel.encode('utf-8', formatter='minimal')):
                        h.update(len(value).to_bytes(8, 'big'))
                        h.update(value)
                self.assertEqual(digest, h.hexdigest())
                for term in expected[row['cis']]:
                    self.assertIn(term, ' '.join(texts))

    def test_heading_comparison_tolerates_split_words_without_rewriting_identity(self):
        baseline = fingerprint(HTML)
        for title in ('P osologie', 'P  osologie', 'P\u00a0osologie', 'P\u202fosologie',
                      '<span>P</span><span>osologie</span>'):
            with self.subTest(title=title):
                changed = HTML.replace('Posologie', title)
                self.assertNotEqual(fingerprint(changed), baseline)
        self.assertEqual(len(fingerprint(HTML.replace('Comment utiliser', 'Comment recevoir')
                                        .replace('Comment prendre', 'Comment recevoir'))), 64)

    def test_insufficient_or_error_panels_remain_rejected(self):
        for panel_id in ('tabpanel-rcp-panel', 'tabpanel-notice-panel'):
            for content in ('<h1>Résumé des caractéristiques du produit</h1>',
                            '<h1>Notice : information du patient</h1>',
                            '<h1>Erreur BDPM</h1><p>Service indisponible.</p>',
                            '<p>' + 'Texte sans rubrique médicale. ' * 50 + '</p>'):
                soup = BeautifulSoup(HTML, 'html5lib')
                panel = soup.find(id=panel_id)
                panel.clear()
                panel.append(BeautifulSoup(content, 'html.parser'))
                with self.subTest(panel=panel_id, content=content[:50]):
                    with self.assertRaises(RcpNormalizationError):
                        fingerprint(str(soup))

    def test_decoding_is_byte_based_and_strict(self):
        raw = HTML.encode('utf-8')
        expected = normalize_bdpm_html(raw)
        self.assertEqual(normalize_bdpm_html(b'\xef\xbb\xbf' + raw), expected)
        for declaration in ['windows-1252', 'imaginary-codec', 'utf-16']:
            contradictory = HTML.replace('charset="utf-8"', 'charset="' + declaration + '"')
            self.assertEqual(normalize_bdpm_html(contradictory.encode('utf-8')), expected)
        legacy = HTML.replace('charset="utf-8"', 'charset="windows-1252"').encode('cp1252')
        self.assertEqual(normalize_bdpm_html(legacy), expected)
        legacy_http_equiv = HTML.replace('<meta charset="utf-8">',
            '<meta http-equiv="Content-Type" content="text/html; charset=windows-1252">').encode('cp1252')
        self.assertEqual(normalize_bdpm_html(legacy_http_equiv), expected)
        invalid = [raw + b'\xff', legacy.replace(b'windows-1252', b'utf-8'),
                   legacy.replace(b'windows-1252', b'iso-8859-1'), legacy + b'\x81',
                   HTML.encode('utf-16')]
        for value in invalid:
            with self.subTest(raw=value[:70]), self.assertRaises(RcpNormalizationError):
                normalize_bdpm_html(value)

    def test_four_synthetic_malformed_pages(self):
        for row in json.loads((FIXTURES / 'manifest.json').read_text()):
            with self.subTest(cis=row['cis']):
                raw = gzip.decompress((FIXTURES / (row['cis'] + '.html.gz')).read_bytes())
                self.assertEqual(hashlib.sha256(raw).hexdigest(), row['raw_sha256'])
                html = raw.decode('utf-8')
                self.assertIn('</BODY>', html)
                soup = BeautifulSoup(html, 'html5lib')
                main = soup.select_one('main#content[role="main"]')
                panels = [soup.select_one('#tabpanel-' + key + '-panel') for key in ['rcp', 'notice']]
                for panel in panels:
                    self.assertTrue(any(parent is main for parent in panel.parents))
                    self.assertFalse(any(parent is other for other in panels for parent in panel.parents))
                digest = fingerprint(html)
                self.assertEqual(len(digest), 64)
                self.assertEqual(digest, fingerprint(html.replace('nonce="', 'data-nonce="')))


class NormalizationPersistenceTests(unittest.TestCase):
    setUp = ingestion_tests.RcpIngestionTests.setUp
    run_batch = ingestion_tests.RcpIngestionTests.run_batch
    count = ingestion_tests.RcpIngestionTests.count

    def html_result(self):
        return ingestion_tests.resolved(reference=RcpReference('BDPM', 'HTML', bdpm_page_url('00000001'), None))

    def ingest_html(self, html=HTML, **kwargs):
        return self.run_batch([self.html_result()], handler=lambda _: ingestion_tests.response(
            html.encode('utf-8'), content_type='text/html; charset=utf-8'), **kwargs)

    def test_raw_differences_share_logical_identity_and_preserve_every_association(self):
        first = self.ingest_html().outcomes[0].acquisition
        second = self.ingest_html(HTML.replace('alpha', 'beta')).outcomes[0].acquisition
        self.assertNotEqual(first.raw_sha256, second.raw_sha256)
        self.assertEqual(first.normalized_sha256, second.normalized_sha256)
        self.assertEqual(first.normalization_version, BDPM_HTML_NORMALIZATION_VERSION)
        self.ingest_html(HTML.replace('alpha', 'beta'))
        docs = self.catalog.for_cis('00000001', snapshot_id='first')
        self.assertEqual(len(docs), 3)
        self.assertEqual(self.count('bdpm_rcp_document_raw'), 2)
        self.assertEqual({x.acquisition.normalized_sha256 for x in docs}, {first.normalized_sha256})
        self.assertEqual(self.catalog.read(first.sha256), HTML.encode('utf-8'))
        third = self.ingest_html(HTML.replace('Information de la notice', 'Nouvelle information de la notice', 1))
        self.assertNotEqual(first.normalized_sha256, third.outcomes[0].acquisition.normalized_sha256)
        self.assertEqual(self.count('bdpm_rcp_document_raw'), 3)

    def test_normalization_failure_keeps_raw_and_resolution_context(self):
        html = HTML.replace('id="tabpanel-notice-panel"', 'id="missing-notice"')
        result = self.ingest_html(html)
        self.assertEqual(result.failures, ())
        self.assertEqual(len(result.normalization_failures), 1)
        self.assertEqual(result.validated_documents, ())
        self.assertEqual(self.catalog.for_cis('00000001', snapshot_id='first', validated_only=True), ())
        acquisition = result.normalization_failures[0].acquisition
        self.assertIsNone(acquisition.normalized_sha256)
        self.assertIn('notice', acquisition.normalization_error)
        stored = self.catalog.for_cis('00000001', snapshot_id='first')[0]
        self.assertEqual(stored.association.resolution_status, 'AVAILABLE')
        self.assertEqual(stored.acquisition, acquisition)
        self.assertEqual(self.catalog.read(acquisition.sha256), html.encode('utf-8'))

    def test_http_charset_cannot_change_normalization_or_failure(self):
        media_types = ['text/html', 'text/html; charset=utf-8',
                       'text/html; charset=windows-1252', 'text/html; charset=imaginary-codec',
                       'text/html; charset=utf-16']
        good = HTML.encode('utf-8')
        legacy = HTML.replace('charset="utf-8"', 'charset="windows-1252"').encode('cp1252')
        for raw in [good, legacy, good + b'\xff']:
            fingerprints, errors = set(), set()
            for media_type in media_types:
                result = self.run_batch([self.html_result()], handler=lambda _, mt=media_type:
                    ingestion_tests.response(raw, content_type=mt))
                a = result.outcomes[0].acquisition
                fingerprints.add(a.normalized_sha256)
                errors.add(a.normalization_error)
                self.assertEqual(a.sha256, hashlib.sha256(raw).hexdigest())
                self.assertEqual(self.catalog.read(a.sha256), raw)
            self.assertEqual(len(fingerprints), 1)
            self.assertEqual(len(errors), 1)
            if raw == good + b'\xff':
                self.assertEqual(fingerprints, {None})
                self.assertNotEqual(errors, {None})
            else:
                self.assertEqual(fingerprints, {normalize_bdpm_html(good)})
                self.assertEqual(errors, {None})

    def test_raw_and_logical_inventories_use_separate_identities(self):
        first = self.ingest_html().outcomes[0]
        self.ingest_html()
        self.assertEqual(len(self.catalog.inventory(snapshot_id='first')), 1)
        self.assertEqual(len(self.catalog.logical_inventory(snapshot_id='first')), 1)
        self.catalog.record('first', replace(first.acquisition, normalization_version='another-contract'),
                            first.associations, HTML.encode('utf-8'))
        self.catalog.record('first', replace(first.acquisition, normalized_sha256=None,
            normalization_version='failed-contract', normalization_error='Explicit validation failure'),
            first.associations, HTML.encode('utf-8'))
        self.assertEqual(len(self.catalog.inventory(snapshot_id='first')), 1)
        self.assertEqual(len(self.catalog.logical_inventory(snapshot_id='first')), 2)
        association = replace(first.associations[0], cis='00000002',
            source_page_url=bdpm_page_url('00000002'), document_cis='00000001',
            relation_type='GENERIC_REFERENCE', resolution_method='GENERIC_GROUP', generic_group_id='1785')
        self.catalog.record('first', first.acquisition, (association,), HTML.encode('utf-8'))
        self.assertEqual(len(self.catalog.inventory(snapshot_id='first')), 2)
        self.assertEqual(len(self.catalog.logical_inventory(snapshot_id='first')), 3)
        invalid = self.ingest_html(HTML.replace('id="tabpanel-notice-panel"', 'id="missing"'))
        self.assertFalse(invalid.outcomes[0].acquisition.is_validated)
        self.assertEqual(len(self.catalog.inventory(snapshot_id='first')), 3)
        self.assertEqual(len(self.catalog.logical_inventory(snapshot_id='first')), 3)
        self.assertEqual(len(self.catalog.for_cis('00000001', snapshot_id='first', validated_only=True)), 3)
        self.assertEqual(len(self.catalog.for_cis('00000001', snapshot_id='first')), 5)
        self.assertEqual(len(self.catalog.for_cis('00000002', snapshot_id='first', validated_only=True)), 1)

    def test_validation_flag_does_not_follow_http_or_raw_success_alone(self):
        a = self.ingest_html().outcomes[0].acquisition
        self.assertTrue(a.is_validated)
        for changed in [replace(a, normalized_sha256=None), replace(a, normalization_version=None),
                        replace(a, normalization_error='Invalid document'), replace(a, sha256=None),
                        replace(a, http_status=404), replace(a, error_code='HTTP_ERROR')]:
            self.assertFalse(changed.is_validated)

    def test_pdf_uses_exact_raw_hash(self):
        acquisition = self.run_batch().outcomes[0].acquisition
        self.assertEqual(acquisition.raw_sha256, acquisition.normalized_sha256)
        self.assertEqual(acquisition.normalization_version, 'raw-pdf')
        self.assertIsNone(acquisition.normalization_error)
        self.assertTrue(acquisition.is_validated)

    def test_legacy_read_and_migration_preserve_immutable_history(self):
        from drug_data_sync.bdpm.rcp_catalog import SCHEMA
        raw = ingestion_tests.PDF
        digest = hashlib.sha256(raw).hexdigest()
        with closing(sqlite3.connect(self.database)) as c, c:
            c.executescript(SCHEMA)
            c.execute('INSERT INTO bdpm_rcp_document_raw VALUES (?, ?)', (digest, raw))
            c.execute("INSERT INTO bdpm_rcp_acquisition VALUES (1,'first','url',NULL,'time','application/pdf',?,200,NULL,NULL)", (digest,))
            c.execute("INSERT INTO bdpm_rcp_association VALUES (1,'00000001','page','EMA','PDF','fr','AVAILABLE','reason')")
            c.execute("CREATE TRIGGER bdpm_rcp_acquisition_no_update BEFORE UPDATE ON bdpm_rcp_acquisition BEGIN SELECT RAISE(ABORT,'RCP history is immutable'); END")
        before_bytes = self.database.read_bytes()
        before = self.catalog.for_cis('00000001', snapshot_id='first')
        self.assertEqual(self.database.read_bytes(), before_bytes)
        self.assertIsNone(before[0].acquisition.normalized_sha256)
        self.assertEqual(self.catalog.logical_inventory(snapshot_id='first'), ())
        self.assertEqual(self.catalog.for_cis('00000001', snapshot_id='first', validated_only=True), ())
        self.catalog.initialize('first')
        self.catalog.initialize('first')
        self.assertEqual(before, self.catalog.for_cis('00000001', snapshot_id='first'))
        self.assertEqual(self.catalog.read(digest), raw)
        self.run_batch()
        self.assertEqual(self.count('bdpm_rcp_document_raw'), 1)
        self.assertEqual(len(self.catalog.for_cis('00000001', snapshot_id='first')), 2)
        with closing(sqlite3.connect(self.database)) as c:
            with self.assertRaises(sqlite3.IntegrityError):
                c.execute('UPDATE bdpm_rcp_acquisition SET retrieved_at=\'changed\'')
