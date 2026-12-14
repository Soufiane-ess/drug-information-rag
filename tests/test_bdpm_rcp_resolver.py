"""Offline RCP reference classification and bounded HTTP behavior via MockTransport."""

from collections.abc import Callable
from dataclasses import FrozenInstanceError, astuple, replace
import gzip
import hashlib
import json
from pathlib import Path
import unittest

import httpx

from drug_data_sync.bdpm.cis_repository import BdpmCisCandidate
from drug_data_sync.bdpm.rcp_resolver import (
    RcpResolver, USER_AGENT, bdpm_page_url, classify_rcp_html,
)


CIS = '60004932'
EMA_URL = 'https://www.ema.europa.eu/fr/documents/product-information/example-epar-product-information_fr.pdf'
DIRECT = '''<button role="tab" aria-controls="document">Résumé des caractéristiques du produit</button>
<div role="tabpanel" id="document"><head><title>Résumé des Caractéristiques du Produit</title></head>
<p><a name="RcpDenomination"><span>1. DENOMINATION DU MEDICAMENT</span></a></p>
<p><a name="RcpCompoQualiQuanti"><span>2. COMPOSITION QUALITATIVE ET QUANTITATIVE</span></a></p>
<p><a name="RcpFormePharma"><span>3. FORME PHARMACEUTIQUE</span></a></p>
<p><a name="RcpDonneesCliniques"><span>4. DONNEES CLINIQUES</span></a></p></div>'''

# Minimal evidence fixtures from the reported official wording, not full captured pages.
HOMEOPATHIC_TYPE = ('Ce médicament est un médicament homéopathique à nom commun soumis à '
                    '<a href="/glossaire">enregistrement</a> .')
HOMEOPATHIC_POLICY = ('Aucune indication thérapeutique, aucune posologie et aucune notice ne sont '
                      'attribuées aux médicaments homéopathiques à nom commun.')
HOMEOPATHIC_PAGE = f'<p>{HOMEOPATHIC_TYPE}</p><p>{HOMEOPATHIC_POLICY}</p>'
HOMEOPATHIC_CASES = (
    ('60002746', 'ACTAEA RACEMOSA FERRIER'),
    ('60015448', 'GELSEMIUM LEHNING'),
    ('60020616', 'FICUS CARICA macérat glycériné BOIRON'),
)


def panel(content: str) -> str:
    return ('<button role="tab" aria-controls="rcp-content">Résumé des caractéristiques du produit et Notice</button>'
            f'<div id="rcp-content" role="tabpanel">{content}</div>')


def ema_page(url: str = EMA_URL) -> str:
    return panel(f'<p><a href="{url}">Vers le RCP et la notice</a></p>')


def candidate(cis: str = CIS) -> BdpmCisCandidate:
    return BdpmCisCandidate(cis, ' NOM SOURCE ', 'forme', 'orale;intraveineuse', 'autorisation active',
                            'procédure nationale', 'commercialisé', 'date source', '', '', 'titulaire', 'Non')


class RcpClassifierTests(unittest.TestCase):
    def test_direct_bdpm_rcp_reference_and_provenance(self) -> None:
        result = classify_rcp_html(CIS, DIRECT)
        self.assertEqual((result.status, result.references[0].source, result.references[0].document_type), ('AVAILABLE', 'BDPM', 'HTML'))
        self.assertEqual(result.references[0].url, bdpm_page_url(CIS))
        self.assertEqual(result.source_page_url, result.references[0].url)
        self.assertIsNone(result.error)
        with self.assertRaises(FrozenInstanceError):
            setattr(result, 'status', 'UNRESOLVED')

    def test_semantic_headings_without_tabs_and_variable_case_accents_whitespace(self) -> None:
        html = '<h1>Résumé des Caractéristiques du Produit</h1>' + ''.join(
            f'<h2>{number} . {text}</h2>' for number, text in enumerate((
                'DÉNOMINATION DU MÉDICAMENT', 'COMPOSITION QUALITATIVE ET QUANTITATIVE',
                'Forme\n pharmaceutique', 'DONNÉES CLINIQUES'), 1))
        self.assertEqual(classify_rcp_html(CIS, html).status, 'AVAILABLE')

    def test_navigation_only_title_or_incomplete_headings_are_not_embedded_rcp(self) -> None:
        variants = [
            '<title>Résumé des caractéristiques du produit</title><nav>' + ''.join(
                f'<a href="#section-{i}">{text}</a>' for i, text in enumerate((
                    '1. DENOMINATION DU MEDICAMENT', '2. COMPOSITION QUALITATIVE ET QUANTITATIVE',
                    '3. FORME PHARMACEUTIQUE', '4. DONNEES CLINIQUES'))) + '</nav>',
            '<h1>Résumé des caractéristiques du produit</h1>',
            DIRECT.replace('4. DONNEES CLINIQUES', 'A different heading'),
        ]
        for html in variants:
            with self.subTest(html=html):
                self.assertEqual(classify_rcp_html(CIS, html).status, 'UNRESOLVED')

    def test_script_template_and_leaflet_content_are_not_rcp_evidence(self) -> None:
        for html in (f'<script>{DIRECT}</script>', f'<template>{DIRECT}</template>',
                     f'<script>{ema_page()}</script>', f'<template>{ema_page()}</template>',
                     '<h1>Notice patient</h1><p>1. QU’EST-CE QUE CE MEDICAMENT ?</p>'):
            with self.subTest(html=html):
                self.assertEqual(classify_rcp_html(CIS, html).status, 'UNRESOLVED')

    def test_ema_link_extracted_exactly_with_query_and_fragment(self) -> None:
        url = EMA_URL + '?download=1&language=fr#annex-i'
        result = classify_rcp_html(CIS, ema_page(url.replace('&', '&amp;')))
        self.assertEqual((result.status, result.references[0].source, result.references[0].document_type), ('AVAILABLE', 'EMA', 'PDF'))
        self.assertEqual(result.references[0].url, url)
        self.assertEqual(result.source_page_url, bdpm_page_url(CIS))

    def test_protocol_relative_and_base_relative_ema_links(self) -> None:
        relative = EMA_URL.removeprefix('https:')
        self.assertEqual(classify_rcp_html(CIS, ema_page(relative)).references[0].url, EMA_URL)
        html = '<base href="https://www.ema.europa.eu/fr/documents/product-information/">' + ema_page(
            'example-epar-product-information_fr.pdf')
        self.assertEqual(classify_rcp_html(CIS, html).references[0].url, EMA_URL)

    def test_explicit_rcp_link_without_tabs_is_supported(self) -> None:
        for label in ('Résumé des caractéristiques du produit', 'Product information', 'Informations sur le produit'):
            with self.subTest(label=label):
                html = f'<a href="{EMA_URL}">{label}</a>'
                self.assertEqual(classify_rcp_html(CIS, html).references[0].url, EMA_URL)

    def test_unrelated_external_and_non_product_links_ignored(self) -> None:
        for url in ('https://example.org/product-information/example_fr.pdf',
                    EMA_URL.replace('www.ema.europa.eu', 'www.ema.europa.eu.example.org'),
                    EMA_URL.replace('https:', 'http:'), EMA_URL.replace('.pdf', '.html'),
                    'https://www.ema.europa.eu/',
                    'https://www.ema.europa.eu/fr/documents/other/file_fr.pdf',
                    EMA_URL.replace('www.ema', 'user@www.ema'), 'http://['):
            with self.subTest(url=url):
                result = classify_rcp_html(CIS, ema_page(url))
                self.assertEqual(result.status, 'UNRESOLVED')
                self.assertEqual(result.references, ())

    def test_unrelated_footer_link_even_to_an_ema_pdf_does_not_qualify(self) -> None:
        html = f'<footer><a href="{EMA_URL}">Autre document</a></footer>'
        self.assertEqual(classify_rcp_html(CIS, html).status, 'UNRESOLVED')

    def test_duplicate_links_deduplicated_and_distinct_documents_preserved(self) -> None:
        first = f'<a href="{EMA_URL}">Vers le RCP</a>'
        repeated = classify_rcp_html(CIS, panel(first + first))
        self.assertEqual(tuple(r.url for r in repeated.references), (EMA_URL,))
        other = EMA_URL.replace('example-', 'another-')
        result = classify_rcp_html(CIS, panel(first + f'<a href="{other}">Vers le RCP</a>'))
        self.assertEqual(result.status, 'AVAILABLE')
        self.assertEqual(tuple(r.url for r in result.references), tuple(sorted((EMA_URL, other))))
        self.assertIsNone(result.error)

    def test_generic_filename_languages_fr_en_de_and_others(self) -> None:
        for language in ('fr', 'en', 'de', 'es', 'uk', 'ja'):
            with self.subTest(language=language):
                url = EMA_URL.replace('_fr.pdf', f'_{language}.pdf')
                result = classify_rcp_html(CIS, ema_page(url))
                self.assertEqual(result.status, 'AVAILABLE')
                self.assertEqual(result.references[0].url, url)
                self.assertEqual(result.references[0].language, language)
        upper = EMA_URL.replace('_fr.pdf', '_DE.PDF')
        self.assertEqual(classify_rcp_html(CIS, ema_page(upper)).references[0].language, 'de')

    def test_unknown_filename_language_is_preserved_without_path_or_query_inference(self) -> None:
        for suffix in ('.pdf', '_document.pdf', '_v2.pdf'):
            with self.subTest(suffix=suffix):
                url = EMA_URL.replace('_fr.pdf', suffix) + '?language=fr'
                result = classify_rcp_html(CIS, ema_page(url))
                self.assertEqual(result.status, 'AVAILABLE')
                self.assertEqual(result.references[0].url, url)
                self.assertIsNone(result.references[0].language)

    def test_french_and_english_references_retained_in_deterministic_url_order(self) -> None:
        english = EMA_URL.replace('_fr.pdf', '_en.pdf')
        links = [f'<a href="{url}">Vers le RCP</a>' for url in (EMA_URL, english)]
        result = classify_rcp_html(CIS, panel(''.join(links)))
        self.assertEqual(result.status, 'AVAILABLE')
        self.assertEqual({r.language for r in result.references}, {'fr', 'en'})
        self.assertEqual(tuple(r.url for r in result.references), tuple(sorted((EMA_URL, english))))
        self.assertEqual(result, classify_rcp_html(CIS, panel(''.join(reversed(links)))))

    def test_bdpm_html_and_multiple_ema_references_coexist(self) -> None:
        english = EMA_URL.replace('_fr.pdf', '_en.pdf')
        html = DIRECT + panel(f'<a href="{EMA_URL}">Vers le RCP</a><a href="{english}">Vers le RCP</a>')
        result = classify_rcp_html(CIS, html)
        self.assertEqual(result.status, 'AVAILABLE')
        self.assertIsNone(result.error)
        self.assertEqual(len(result.references), 3)
        by_url = {r.url: r for r in result.references}
        self.assertEqual((by_url[bdpm_page_url(CIS)].source, by_url[bdpm_page_url(CIS)].document_type),
                         ('BDPM', 'HTML'))
        self.assertIsNone(by_url[bdpm_page_url(CIS)].language)
        self.assertEqual(by_url[EMA_URL].language, 'fr')
        self.assertEqual(by_url[english].language, 'en')
        with self.assertRaises(FrozenInstanceError):
            setattr(by_url[english], 'language', 'fr')

    def test_available_reference_plus_explicit_no_rcp_is_unresolved_but_preserved(self) -> None:
        # Use distinct panel IDs so both valid semantic regions are independently inspected.
        html = (
            ema_page() + panel('<p>Aucun RCP n’existe pour ce médicament.</p>').replace('rcp-content', 'absence-panel'))
        result = classify_rcp_html(CIS, html)
        self.assertEqual(result.status, 'UNRESOLVED')
        self.assertEqual(result.reason, 'CONFLICTING_EVIDENCE')
        self.assertEqual(tuple(r.url for r in result.references), (EMA_URL,))
        self.assertIsNone(result.error)

    def test_explicit_temporary_message_scoped_to_rcp_panel(self) -> None:
        for message in ('Le document est en cours de mise en ligne.',
                        'Ce document est en cours de mise à jour.',
                        'Le RCP est temporairement indisponible.'):
            with self.subTest(message=message):
                result = classify_rcp_html(CIS, panel(f'<p>{message}</p>'))
                self.assertEqual(result.status, 'TEMPORARILY_UNAVAILABLE')
                self.assertEqual(result.references, ())
                self.assertIsNone(result.error)

    def test_document_publication_elsewhere_is_not_an_rcp_absence_signal(self) -> None:
        for html in ('<p>Le document est en cours de mise en ligne.</p>',
                     panel('<p>Document non disponible.</p>'),
                     '<p>Aucune notice attribuée. Pas d’indication thérapeutique.</p>'):
            with self.subTest(html=html):
                self.assertEqual(classify_rcp_html(CIS, html).status, 'UNRESOLVED')

    def test_explicit_no_rcp_statement(self) -> None:
        # Synthetic unambiguous evidence contract, not a captured BDPM status phrase.
        result = classify_rcp_html(CIS, '<p>Ce médicament ne dispose pas de résumé des caractéristiques du produit.</p>')
        self.assertEqual(result.status, 'NOT_AVAILABLE')
        self.assertIsNone(result.error)
        self.assertEqual(result.references, ())

    def test_conflicting_evidence_is_unresolved(self) -> None:
        result = classify_rcp_html(CIS, DIRECT + panel('<p>Le RCP est en cours de publication.</p>'))
        self.assertEqual(result.status, 'UNRESOLVED')
        self.assertEqual(result.reason, 'CONFLICTING_EVIDENCE')

    def test_unknown_malformed_and_empty_html_remain_observable(self) -> None:
        for html in ('', '<html><', '<h1>Maintenance</h1>', '<p>Page inconnue</p>'):
            with self.subTest(html=html):
                result = classify_rcp_html(CIS, html)
                self.assertEqual(result.status, 'UNRESOLVED')
                self.assertEqual(result.reason, 'UNRECOGNIZED_HTML')
                self.assertIsNone(result.error)

    def test_reported_homeopathic_common_name_cases(self) -> None:
        for cis, name in HOMEOPATHIC_CASES:
            with self.subTest(cis=cis):
                result = classify_rcp_html(cis, f'<h3>{name}</h3>' + HOMEOPATHIC_PAGE)
                self.assertEqual(result.status, 'NOT_APPLICABLE_HOMEOP')
                self.assertEqual(result.reason, 'HOMEOPATHIC_COMMON_NAME_NO_RCP')
                self.assertEqual(result.references, ())
                self.assertIsNone(result.error)
                self.assertEqual(result.source_page_url, bdpm_page_url(cis))

    def test_homeopathic_pattern_is_not_specific_to_reported_cis_or_names(self) -> None:
        result = classify_rcp_html('12345678', '<h3>Unrelated medicine name</h3>' + HOMEOPATHIC_PAGE)
        self.assertEqual((result.status, result.reason), ('NOT_APPLICABLE_HOMEOP', 'HOMEOPATHIC_COMMON_NAME_NO_RCP'))

    def test_homeopathic_pattern_requires_both_explicit_statements(self) -> None:
        variants = [f'<p>{HOMEOPATHIC_TYPE}</p>', f'<p>{HOMEOPATHIC_POLICY}</p>',
                    '<p>Enregistrement homéopathique en procédure nationale</p>' + f'<p>{HOMEOPATHIC_POLICY}</p>',
                    f'<h3>Médicament homéopathique</h3><p>{HOMEOPATHIC_POLICY}</p>',
                    f'<p>{HOMEOPATHIC_TYPE}</p><p>Pas d’indication thérapeutique. Pas de présentation à afficher.</p>']
        for html in variants:
            with self.subTest(html=html):
                result = classify_rcp_html(CIS, html)
                self.assertEqual((result.status, result.reason), ('UNRESOLVED', 'UNRECOGNIZED_HTML'))
                self.assertEqual(result.references, ())

    def test_homeopathic_pattern_rejects_negated_or_changed_assertions(self) -> None:
        for html in (HOMEOPATHIC_PAGE.replace('est un', 'n’est pas un'),
                     HOMEOPATHIC_PAGE.replace('aucune posologie', 'une posologie'),
                     HOMEOPATHIC_PAGE.replace('ne sont attribuées', 'sont attribuées'),
                     HOMEOPATHIC_PAGE.replace('à nom commun.', 'à nom communs.')):
            with self.subTest(html=html):
                self.assertEqual(classify_rcp_html(CIS, html).status, 'UNRESOLVED')

    def test_homeopathic_pattern_accepts_inline_markup_case_accents_and_spacing(self) -> None:
        html = HOMEOPATHIC_PAGE.upper().replace('AUCUNE INDICATION', 'AUCUNE&nbsp; <strong>INDICATION</strong>')
        html = html.replace('POSOLOGIE ET', 'POSOLOGIE\n ET').replace('COMMUN.', 'COMMUN .')
        result = classify_rcp_html(CIS, html)
        self.assertEqual((result.status, result.reason), ('NOT_APPLICABLE_HOMEOP', 'HOMEOPATHIC_COMMON_NAME_NO_RCP'))

    def test_homeopathic_messages_are_page_level_even_with_unrecognized_rcp_panel(self) -> None:
        result = classify_rcp_html(CIS, HOMEOPATHIC_PAGE + panel('<p>Informations générales</p>'))
        self.assertEqual(result.reason, 'HOMEOPATHIC_COMMON_NAME_NO_RCP')

    def test_homeopathic_policy_does_not_override_official_document_references(self) -> None:
        for documents in (DIRECT, ema_page(), DIRECT + ema_page()):
            with self.subTest(documents=documents):
                baseline = classify_rcp_html(CIS, documents)
                result = classify_rcp_html(CIS, HOMEOPATHIC_PAGE + documents)
                self.assertEqual(result, baseline)
                self.assertEqual(result.status, 'AVAILABLE')

    def test_homeopathic_statements_in_scripts_templates_or_attributes_do_not_count(self) -> None:
        for html in (f'<script>{HOMEOPATHIC_PAGE}</script>', f'<template>{HOMEOPATHIC_PAGE}</template>',
                     f'<!-- {HOMEOPATHIC_PAGE} -->',
                     f'<div data-policy="{HOMEOPATHIC_POLICY}">{HOMEOPATHIC_TYPE}</div>'):
            with self.subTest(html=html):
                self.assertEqual(classify_rcp_html(CIS, html).status, 'UNRESOLVED')

    def test_paliperidone_missing_indications_and_generic_group_remain_unresolved(self) -> None:
        html = ("<h3>PALIPERIDONE ZENTIVA</h3><p>Les indications thérapeutiques ne sont pas disponibles.</p>"
                '<p>Ce médicament appartient au(x) groupe(s) générique(s) suivants :</p>'
                '<a href="/groupe-generique/123">PALIPERIDONE - XEPLION</a>')
        result = classify_rcp_html('60007565', html)
        self.assertEqual((result.status, result.reason), ('UNRESOLVED', 'UNRECOGNIZED_HTML'))
        self.assertEqual(result.references, ())


class BdpmAbsenceTests(unittest.TestCase):
    fixtures = Path(__file__).parent / 'fixtures' / 'bdpm_rcp_absence'

    def test_six_synthetic_responses(self) -> None:
        for row in json.loads((self.fixtures / 'manifest.json').read_text()):
            with self.subTest(cis=row['cis']):
                raw = gzip.decompress((self.fixtures / (row['cis'] + '.html.gz')).read_bytes())
                self.assertEqual(hashlib.sha256(raw).hexdigest(), row['raw_sha256'])
                result = classify_rcp_html(row['cis'], raw.decode('utf-8'))
                self.assertEqual((result.status, result.reason), ('NOT_AVAILABLE', row['expected_reason']))
                self.assertEqual(result.references, ())
                self.assertIsNone(result.error)

    def test_descriptive_fiche_requires_complete_evidence(self) -> None:
        html = gzip.decompress((self.fixtures / '60120260.html.gz').read_bytes()).decode('utf-8')
        from bs4 import BeautifulSoup
        for selector in ('main', '#tabpanel-fiche-info-panel', '#autreInfo',
                         '#list-composition-substances-active', '#tab-fiche-info'):
            soup = BeautifulSoup(html, 'html.parser')
            soup.select_one(selector).decompose()
            with self.subTest(missing=selector):
                self.assertEqual(classify_rcp_html('60120260', str(soup)).reason, 'UNRECOGNIZED_HTML')
        self.assertEqual(classify_rcp_html('12345678', html).reason, 'UNRECOGNIZED_HTML')
        # The same page structure works for another CIS without a name-specific rule.
        changed = html.replace('6 012 026 0', '1 234 567 8')
        self.assertEqual(classify_rcp_html('12345678', changed).reason, 'BDPM_NO_RCP')
        for addition in ('<p>Document en cours de publication</p>',
                         '<p>4. DONNEES CLINIQUES</p>'):
            soup = BeautifulSoup(html, 'html.parser')
            soup.find(id='tabpanel-rcp-panel').append(BeautifulSoup(addition, 'html.parser'))
            self.assertEqual(classify_rcp_html('60120260', str(soup)).reason, 'UNRECOGNIZED_HTML')
        soup = BeautifulSoup(html, 'html.parser')
        soup.find('main').append(BeautifulSoup(
            '<button role="tab" aria-controls="tabpanel-rcp-panel">RCP</button>', 'html.parser'))
        self.assertEqual(classify_rcp_html('60120260', str(soup)).reason, 'UNRECOGNIZED_HTML')

    def test_descriptive_only_fiche_still_allows_existing_indirect_resolution(self) -> None:
        raw = gzip.decompress((self.fixtures / '60120260.html.gz').read_bytes()).decode('utf-8')
        raw += ('<p class="text-aip">Importation parallèle du médicament '
                '<a href="/medicament/12345678/extrait">Référence</a></p>')
        requests = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(str(request.url))
            html = raw if str(request.url) == bdpm_page_url('60120260') else DIRECT
            return httpx.Response(200, text=html, headers={'content-type': 'text/html; charset=utf-8'})

        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            result = RcpResolver(client).resolve(candidate('60120260'))
        self.assertEqual(requests, [bdpm_page_url('60120260'), bdpm_page_url('12345678')])
        self.assertEqual((result.status, result.reason), ('AVAILABLE', 'INDIRECT_IMPORTED_MEDICINE_REFERENCE'))
        self.assertEqual(result.references[0].document_cis, '12345678')

    def test_unavailable_requires_visible_official_message_in_main(self) -> None:
        from bs4 import BeautifulSoup
        raw = gzip.decompress((self.fixtures / '60988513.html.gz').read_bytes()).decode('utf-8')
        soup = BeautifulSoup(raw, 'html.parser')
        message = next(p for p in soup.find_all('p') if "Le médicament demandé" in p.get_text())
        text = message.get_text(' ', strip=True)
        for html in (f'<main id="content" role="main"><p>Service indisponible</p></main>',
                     f'<footer><p>{text}</p></footer>',
                     f'<main id="content" role="main"><nav><p>{text}</p></nav></main>',
                     f'<main id="content" role="main"><script>{text}</script></main>',
                     f'<main id="content" role="main"><!-- {text} --></main>'):
            self.assertEqual(classify_rcp_html(CIS, html).reason, 'UNRECOGNIZED_HTML')
        self.assertEqual(classify_rcp_html('12345678', raw).reason, 'BDPM_UNAVAILABLE')
        # Documentary evidence keeps its existing priority for both page types.
        for cis in ('60120260', '60988513'):
            html = gzip.decompress((self.fixtures / (cis + '.html.gz')).read_bytes()).decode('utf-8')
            for document in (DIRECT, ema_page()):
                self.assertEqual(classify_rcp_html(cis, html + document).status, 'AVAILABLE')


class RcpTransportTests(unittest.TestCase):
    def client(self, handler: Callable[[httpx.Request], httpx.Response]) -> httpx.Client:
        client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)
        self.addCleanup(client.close)
        return client

    def html_response(self, html: str = DIRECT) -> httpx.Response:
        return httpx.Response(200, text=html, headers={'Content-Type': 'text/html; charset=utf-8'})

    def test_homeopathic_cases_still_make_normal_bdpm_requests(self) -> None:
        requests: list[str] = []
        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(str(request.url))
            return self.html_response(HOMEOPATHIC_PAGE)
        resolver = RcpResolver(self.client(handler))
        results = resolver.resolve_many(candidate(cis) for cis, _ in HOMEOPATHIC_CASES)
        self.assertEqual(requests, [bdpm_page_url(cis) for cis, _ in HOMEOPATHIC_CASES])
        for result in results:
            self.assertEqual(result.status, 'NOT_APPLICABLE_HOMEOP')
            self.assertEqual(result.reason, 'HOMEOPATHIC_COMMON_NAME_NO_RCP')
            self.assertEqual(result.http_status, 200)

    def test_initial_url_timeout_user_agent_and_no_extra_document_fetch(self) -> None:
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            self.assertEqual(str(request.url), bdpm_page_url(CIS))
            self.assertEqual(request.headers['user-agent'], USER_AGENT)
            self.assertEqual(request.extensions['timeout']['read'], 7.0)
            return self.html_response(ema_page())

        client = self.client(handler)
        result = RcpResolver(client, timeout=7.0).resolve(candidate())
        self.assertEqual(result.references[0].url, EMA_URL)
        self.assertEqual(result.http_status, 200)
        self.assertEqual(result.response_url, bdpm_page_url(CIS))
        self.assertEqual(len(requests), 1)
        self.assertFalse(client.is_closed)

    def test_metadata_does_not_choose_route_or_filter_resolution(self) -> None:
        calls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(str(request.url))
            return self.html_response()

        resolver = RcpResolver(self.client(handler))
        variants = [replace(candidate(), authorization_status=status, commercialization_status='non commercialisé',
                            availability_status='warning', enhanced_monitoring='Oui', procedure_type='centralisée',
                            european_authorization_number='EU/1/X', name='UNRELATED NAME')
                    for status in ('archivée', 'retirée', 'abrogée')]
        for item in variants:
            before = astuple(item)
            result = resolver.resolve(item)
            self.assertEqual(result.references[0].source, 'BDPM')
            self.assertEqual(astuple(item), before)
        self.assertEqual(calls, [bdpm_page_url(CIS)] * 3)
        with self.assertRaises(FrozenInstanceError):
            setattr(variants[0], 'name', 'changed')

    def test_centralized_metadata_alone_cannot_create_an_ema_reference(self) -> None:
        resolver = RcpResolver(self.client(lambda _: self.html_response('<h1>No recognized reference</h1>')))
        item = replace(candidate(), procedure_type='centralisée', european_authorization_number='EU/1/23/456')
        result = resolver.resolve(item)
        self.assertEqual(result.status, 'UNRESOLVED')
        self.assertEqual(result.references, ())
        self.assertIsNone(result.error)

    def test_batch_retains_shared_ema_urls_and_input_order_including_repeated_cis(self) -> None:
        english = EMA_URL.replace('_fr.pdf', '_en.pdf')
        html = panel(f'<a href="{EMA_URL}">Vers le RCP</a><a href="{english}">Vers le RCP</a>')
        resolver = RcpResolver(self.client(lambda _: self.html_response(html)))
        items = [candidate('61816438'), candidate(CIS), candidate('61816438')]
        results = resolver.resolve_many(iter(items))
        self.assertEqual(tuple(r.cis for r in results), tuple(c.cis for c in items))
        expected = tuple(sorted((EMA_URL, english)))
        self.assertEqual(tuple(tuple(ref.url for ref in r.references) for r in results), (expected,) * 3)
        self.assertEqual(resolver.resolve_many([]), ())

    def test_timeout_and_dns_failure_are_explicit_technical_results(self) -> None:
        for error, code in ((httpx.ReadTimeout('timeout'), 'TIMEOUT'),
                            (httpx.ConnectError('DNS failure'), 'TRANSPORT_ERROR')):
            calls: list[str] = []

            def handler(request: httpx.Request) -> httpx.Response:
                calls.append(str(request.url))
                raise error

            with self.subTest(code=code):
                result = RcpResolver(self.client(handler)).resolve(candidate())
                self.assertEqual(result.status, 'UNRESOLVED')
                self.assertIsNotNone(result.error)
                assert result.error is not None
                self.assertEqual(result.error.code, code)
                self.assertEqual(len(calls), 1)
                self.assertIsNone(result.response_url)

    def test_http_404_and_5xx_never_mean_official_document_absence(self) -> None:
        for status in (404, 429, 500, 503):
            with self.subTest(status=status):
                result = RcpResolver(self.client(lambda _: httpx.Response(status))).resolve(candidate())
                self.assertEqual(result.status, 'UNRESOLVED')
                self.assertEqual(result.http_status, status)
                assert result.error is not None
                self.assertEqual(result.error.code, 'HTTP_ERROR')

    def test_batch_continues_after_timeout_http_failure_and_unrecognized_page(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            cis = request.url.path.split('/')[2]
            if cis == '00000001':
                raise httpx.ReadTimeout('timeout')
            if cis == '00000002':
                return httpx.Response(503)
            if cis == '00000003':
                return self.html_response('Unknown content')
            return self.html_response()

        results = RcpResolver(self.client(handler)).resolve_many(candidate(f'{i:08d}') for i in range(1, 5))
        self.assertEqual(len(results), 4)
        self.assertTrue(all(r.status == 'UNRESOLVED' for r in results[:3]))
        self.assertTrue(all(r.error is not None for r in results[:2]))
        self.assertIsNone(results[2].error)
        self.assertEqual(results[3].status, 'AVAILABLE')

    def test_same_cis_redirect_is_followed_and_original_provenance_preserved(self) -> None:
        urls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            urls.append(str(request.url))
            if len(urls) == 1:
                return httpx.Response(302, headers={'Location': '?view=rcp'})
            return self.html_response()

        result = RcpResolver(self.client(handler)).resolve(candidate())
        self.assertEqual(result.status, 'AVAILABLE')
        self.assertEqual(result.source_page_url, bdpm_page_url(CIS))
        self.assertEqual(result.response_url, bdpm_page_url(CIS) + '?view=rcp')
        self.assertEqual(len(urls), 2)

    def test_redirect_to_external_host_or_another_cis_is_not_followed(self) -> None:
        for location in (EMA_URL, 'https://example.org/', bdpm_page_url('00000001'), 'http://[', '?q=\x00'):
            calls: list[str] = []

            def handler(request: httpx.Request) -> httpx.Response:
                calls.append(str(request.url))
                return httpx.Response(302, headers={'Location': location})

            with self.subTest(location=location):
                result = RcpResolver(self.client(handler)).resolve(candidate())
                assert result.error is not None
                expected_code = 'TRANSPORT_ERROR' if location == '?q=\x00' else 'REDIRECT_ERROR'
                self.assertEqual(result.error.code, expected_code)
                self.assertEqual(len(calls), 1)

    def test_redirect_loop_is_bounded_even_when_client_auto_follow_is_enabled(self) -> None:
        calls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(str(request.url))
            return httpx.Response(302, headers={'Location': '?again=1'})

        result = RcpResolver(self.client(handler), max_redirects=2).resolve(candidate())
        assert result.error is not None
        self.assertEqual(result.error.code, 'REDIRECT_ERROR')
        self.assertEqual(len(calls), 3)

    def test_redirect_without_location_is_explicit_failure(self) -> None:
        result = RcpResolver(self.client(lambda _: httpx.Response(302))).resolve(candidate())
        assert result.error is not None
        self.assertEqual(result.error.code, 'REDIRECT_ERROR')

    def test_unexpected_pdf_or_json_content_type_is_not_classified_as_html(self) -> None:
        for media_type in ('application/pdf', 'application/json', ''):
            with self.subTest(media_type=media_type):
                response = httpx.Response(200, content=b'not html', headers={'Content-Type': media_type})
                result = RcpResolver(self.client(lambda _: response)).resolve(candidate())
                assert result.error is not None
                self.assertEqual(result.error.code, 'UNEXPECTED_CONTENT_TYPE')

    def test_header_and_stream_response_size_limits(self) -> None:
        responses = [httpx.Response(200, content=b'x' * 100, headers={'Content-Type': 'text/html'}),
                     httpx.Response(200, stream=httpx.ByteStream(b'x' * 100), headers={'Content-Type': 'text/html'})]
        for response in responses:
            with self.subTest(headers=response.headers):
                result = RcpResolver(self.client(lambda _: response), max_response_bytes=50).resolve(candidate())
                assert result.error is not None
                self.assertEqual(result.error.code, 'RESPONSE_TOO_LARGE')

    def test_http_charset_and_html_meta_charset_are_used(self) -> None:
        for media_type, html in (('text/html; charset=windows-1252', DIRECT),
                                 ('text/html', '<meta charset="windows-1252">' + DIRECT)):
            with self.subTest(media_type=media_type):
                response = httpx.Response(200, content=html.encode('cp1252'), headers={'Content-Type': media_type})
                result = RcpResolver(self.client(lambda _: response)).resolve(candidate())
                self.assertEqual(result.status, 'AVAILABLE')

    def test_invalid_declared_encoding_is_a_technical_error(self) -> None:
        for media_type in ('text/html; charset=utf-8', 'text/html; charset=imaginary-codec'):
            response = httpx.Response(200, content=b'\xff', headers={'Content-Type': media_type})
            result = RcpResolver(self.client(lambda _: response)).resolve(candidate())
            assert result.error is not None
            self.assertEqual(result.error.code, 'DECODING_ERROR')

    def test_invalid_cis_does_not_make_a_network_request_or_abort_batch(self) -> None:
        def handler(_: httpx.Request) -> httpx.Response:
            self.fail('Invalid CIS must not be fetched')

        result = RcpResolver(self.client(handler)).resolve(candidate('../bad'))
        assert result.error is not None
        self.assertEqual(result.error.code, 'INVALID_CIS')

    def test_invalid_http_configuration_rejected(self) -> None:
        client = self.client(lambda _: self.html_response())
        for timeout in (0.0, -1.0, float('inf'), float('nan')):
            with self.subTest(timeout=timeout), self.assertRaises(ValueError):
                RcpResolver(client, timeout=timeout)
        with self.assertRaises(ValueError):
            RcpResolver(client, max_response_bytes=0)
        with self.assertRaises(ValueError):
            RcpResolver(client, max_redirects=-1)


if __name__ == '__main__':
    unittest.main()
