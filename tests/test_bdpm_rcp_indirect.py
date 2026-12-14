"""One-hop offline resolution using synthetic BDPM-shaped pages."""
from dataclasses import replace
from pathlib import Path
import unittest

import httpx

from drug_data_sync.bdpm.rcp_resolver import RcpResolver, bdpm_page_url
from tests.test_bdpm_rcp_resolver import DIRECT, HOMEOPATHIC_PAGE, candidate, ema_page, panel
from tests import test_bdpm_rcp_ingestion as ingestion_tests
from tests.test_bdpm_rcp_ingestion import response, HTML

FIXTURES = Path(__file__).parent / 'fixtures' / 'bdpm_rcp_indirect'
PAIRS = {
    '60061709': '60371679', '60064527': '60491130', '60074432': '63398507',
    '60079721': '63398507', '60092811': '67772596', '60127970': '66684969',
    '60167235': '62635259', '60187348': '66159149', '60200678': '63398507',
    '60236546': '66159149', '60263461': '63398507',
}


def imported(target: str) -> str:
    return ("<p class='text-aip'>Ce médicament est mis sur le marché en France en tant "
            f"qu'importation parallèle du médicament <a href='{target}'>Référence</a></p>")


def group_url(cis: str, group: str) -> str:
    return f'https://base-donnees-publique.medicaments.gouv.fr/medicament/affiche/groupe-generique/{cis}/{group}'


class IndirectResolutionTests(unittest.TestCase):
    def resolve(self, cis: str, pages: dict[str, str | int]):
        self.requests: list[str] = []
        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            self.requests.append(url)
            page = pages.get(url, 404)
            return httpx.Response(page if isinstance(page, int) else 200,
                                  text='' if isinstance(page, int) else page,
                                  headers={'content-type': 'text/html; charset=utf-8'})
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            return RcpResolver(client).resolve(candidate(cis))

    def test_direct_nested_ema_url_prevents_generic_fallback(self):
        cis='62024905'
        url='https://www.ema.europa.eu/fr/documents/product-information/sitagliptin/metformin-hydrochloride-mylan-epar-product-information_fr.pdf'
        group=group_url(cis,'1785')
        result=self.resolve(cis,{bdpm_page_url(cis):ema_page(url)+f'<a href="{group}">Groupe générique</a>'})
        self.assertEqual(result.status,'AVAILABLE')
        self.assertEqual([r.url for r in result.references],[url])
        self.assertEqual(result.references[0].relation_type,'DIRECT')
        self.assertEqual(self.requests,[bdpm_page_url(cis)])

    def test_present_rejected_rcp_link_requires_manual_review_without_fallback(self):
        cis='62024905';group=group_url(cis,'1785')
        for url in ('https://example.org/document.pdf','http://www.ema.europa.eu/fr/documents/product-information/document.pdf',
                    'https://www.ema.europa.eu/product/non-pdf','http://[bad'):
            with self.subTest(url=url):
                result=self.resolve(cis,{bdpm_page_url(cis):ema_page(url)+f'<a href="{group}">Groupe générique</a>'})
                self.assertEqual(result.status,'UNRESOLVED')
                self.assertEqual(result.reason,'UNRECOGNIZED_RCP_LINK_MANUAL_REVIEW')
                self.assertEqual(self.requests,[bdpm_page_url(cis)])

    def test_missing_tab_or_empty_panel_allows_generic_lookup(self):
        cis='62024905';group=group_url(cis,'1785')
        for content in ('',panel(''),panel('<a href="">RCP</a>'),panel('<a href="#rcp">RCP</a>')):
            with self.subTest(content=content):
                self.resolve(cis,{bdpm_page_url(cis):content+f'<a href="{group}">Groupe générique</a>',group:'<main></main>'})
                self.assertEqual(self.requests,[bdpm_page_url(cis),group])

    def test_synthetic_imported_pairs_html_and_ema(self):
        for cis, owner in PAIRS.items():
            for document in (DIRECT, ema_page()):
                with self.subTest(cis=cis, ema=document != DIRECT):
                    result = self.resolve(cis, {bdpm_page_url(cis): (FIXTURES / f'{cis}.html').read_text(),
                                                bdpm_page_url(owner): document})
                    self.assertEqual(result.status, 'AVAILABLE')
                    self.assertEqual(result.reason, 'INDIRECT_IMPORTED_MEDICINE_REFERENCE')
                    self.assertEqual(len(result.references), 1)
                    ref = result.references[0]
                    self.assertEqual((ref.requested_cis, ref.document_cis), (cis, owner))
                    self.assertEqual(ref.relation_type, 'IMPORTED_MEDICINE_REFERENCE')
                    self.assertEqual(ref.resolution_method, 'DIRECT_REFERENCE_LINK')
                    self.assertEqual(self.requests, [bdpm_page_url(cis), bdpm_page_url(owner)])

    def test_synthetic_generic_groups(self):
        for cis, group, owner in [('60007565', '1785', '68716209'), ('60150969', '1786', '65554816')]:
            with self.subTest(group=group):
                result = self.resolve(cis, {bdpm_page_url(cis): (FIXTURES / f'{cis}.html').read_text(),
                    group_url(cis, group): (FIXTURES / f'group-{group}.html').read_text(),
                    bdpm_page_url(owner): DIRECT})
                self.assertEqual(result.status, 'AVAILABLE')
                ref = result.references[0]
                self.assertEqual((ref.requested_cis, ref.document_cis, ref.generic_group_id), (cis, owner, group))
                self.assertEqual(ref.relation_type, 'GENERIC_REFERENCE')
                self.assertEqual(ref.resolution_method, 'GENERIC_GROUP')

    def test_precedence_and_homeopathy(self):
        for cis, content, status in [('60061709', DIRECT, 'AVAILABLE'),
                *[(cis, HOMEOPATHIC_PAGE, 'NOT_APPLICABLE_HOMEOP') for cis in ('60002746','60015448','60020616')]]:
            result = self.resolve(cis, {bdpm_page_url(cis): content + imported(bdpm_page_url('60371679'))})
            self.assertEqual(result.status, status)
            self.assertEqual(len(self.requests), 1)
            if status == 'AVAILABLE':
                self.assertEqual(result.references[0].document_cis, cis)
            else:
                self.assertEqual(result.reason, 'HOMEOPATHIC_COMMON_NAME_NO_RCP')

    def test_bad_links_unrelated_bold_and_self(self):
        cis = '60120260'
        for link in [bdpm_page_url(cis), 'https://evil.test/medicament/60371679/extrait',
                     'https://base-donnees-publique.medicaments.gouv.fr@evil.test/medicament/60371679/extrait',
                     '/medicament/abc/extrait', 'http://[bad', '/medicament/60371679/extrait?x=1']:
            result = self.resolve(cis, {bdpm_page_url(cis): imported(link)})
            self.assertEqual(result.status, 'UNRESOLVED')
            self.assertEqual(len(self.requests), 1)
        result = self.resolve(cis, {bdpm_page_url(cis): '<p>Autre médicament <a class="fr-text-bold" href="/medicament/60371679/extrait">Autre</a></p>'})
        self.assertEqual(result.status, 'UNRESOLVED')
        self.assertEqual(len(self.requests), 1)

    def test_missing_no_rcp_and_cycle_stop_after_one_hop(self):
        cis, owner = '60061709', '60371679'
        for page in [404, '<p>Pas de document reconnu</p>', imported(bdpm_page_url(cis)), imported(bdpm_page_url('60064527'))]:
            result = self.resolve(cis, {bdpm_page_url(cis): imported(bdpm_page_url(owner)), bdpm_page_url(owner): page})
            self.assertEqual(result.status, 'UNRESOLVED')
            self.assertEqual(self.requests, [bdpm_page_url(cis), bdpm_page_url(owner)])

    def test_multiple_groups_and_owners_ignore_unrelated_bold(self):
        cis = '60007565'
        group = (FIXTURES / 'group-1785.html').read_text()
        extra = '<li role="listitem"><a class="fr-text-bold" href="/medicament/65554816/extrait">Second</a></li>'
        group = group.replace('<ul role="list">', '<ul role="list">' + extra)
        group += '<a class="fr-text-bold" href="/medicament/60064527/extrait">Unrelated</a>'
        links = ''.join(f'<a href="{group_url(cis, g)}">Groupe</a>' for g in ['1785','1786','1785'])
        result = self.resolve(cis, {bdpm_page_url(cis): links,
            group_url(cis, '1785'): group, group_url(cis, '1786'): group,
            bdpm_page_url('68716209'): DIRECT, bdpm_page_url('65554816'): DIRECT})
        self.assertEqual(len(result.references), 4)
        self.assertEqual({r.document_cis for r in result.references}, {'68716209', '65554816'})
        self.assertEqual(len(self.requests), 5)

    def test_multiple_imported_candidates_deduplicated(self):
        cis = '60061709'
        links = ''.join(imported(bdpm_page_url(owner)) for owner in ['60371679', '60491130', '60371679'])
        result = self.resolve(cis, {bdpm_page_url(cis): links,
            bdpm_page_url('60371679'): DIRECT, bdpm_page_url('60491130'): DIRECT})
        self.assertEqual({r.document_cis for r in result.references}, {'60371679', '60491130'})
        self.assertEqual(len(result.references), 2)
        self.assertEqual(len(self.requests), 3)

    def test_unsupported_group_markup_and_missing_group(self):
        cis = '60007565'
        link = f'<a href="{group_url(cis, "1785")}">Groupe</a>'
        for group in [404, '<main><a class="fr-text-bold" href="/medicament/68716209/extrait">Autre</a></main>']:
            result = self.resolve(cis, {bdpm_page_url(cis): link, group_url(cis, '1785'): group})
            self.assertEqual(result.status, 'UNRESOLVED')
            self.assertEqual(len(self.requests), 2)


class IndirectPersistenceTests(unittest.TestCase):
    setUp = ingestion_tests.RcpIngestionTests.setUp
    run_batch = ingestion_tests.RcpIngestionTests.run_batch
    def test_shared_owner_and_direct_association(self):
        owner = '00000001'
        from drug_data_sync.bdpm.rcp_resolver import classify_rcp_html
        direct = classify_rcp_html(owner, HTML.decode('cp1252'))
        indirect = replace(direct, cis='00000002', source_page_url=bdpm_page_url('00000002'),
            reason='INDIRECT_GENERIC_REFERENCE', references=(replace(direct.references[0],
                requested_cis='00000002', relation_type='GENERIC_REFERENCE',
                resolution_method='GENERIC_GROUP', generic_group_id='1785'),))
        result = self.run_batch([direct, indirect], handler=lambda _: response(HTML, content_type='text/html'))
        self.assertEqual(len(result.outcomes), 1)
        self.assertEqual(len(self.requests), 1)
        stored = self.catalog.for_cis('00000002', snapshot_id='first')[0]
        self.assertEqual(stored.association.requested_cis, '00000002')
        self.assertEqual(stored.association.document_cis, owner)
        self.assertEqual(stored.association.generic_group_id, '1785')
        self.assertEqual(stored.association.relation_type, 'GENERIC_REFERENCE')
        self.assertEqual(self.catalog.for_cis(owner, snapshot_id='first')[0].association.relation_type, 'DIRECT')
        self.assertEqual(len({r.sha256 for r in self.catalog.inventory(snapshot_id='first')}), 1)

    def test_legacy_catalog_read_and_additive_migration(self):
        import sqlite3
        from contextlib import closing
        from drug_data_sync.bdpm.rcp_catalog import SCHEMA
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.executescript(SCHEMA)
            connection.execute("INSERT INTO bdpm_rcp_acquisition VALUES (1, 'first', 'url', NULL, 'time', NULL, NULL, 404, 'HTTP_ERROR', 'HTTP 404')")
            connection.execute("INSERT INTO bdpm_rcp_association VALUES (1, '00000001', 'page', 'BDPM', 'HTML', NULL, 'AVAILABLE', 'OFFICIAL_DOCUMENT_REFERENCES')")
            connection.execute("CREATE TRIGGER bdpm_rcp_association_no_update BEFORE UPDATE ON bdpm_rcp_association BEGIN SELECT RAISE(ABORT, 'RCP history is immutable'); END")
        old = self.catalog.for_cis('00000001', snapshot_id='first', include_failures=True)
        self.assertEqual(old[0].association.document_cis, '00000001')
        self.catalog.initialize('first')
        self.catalog.initialize('first')
        self.assertEqual(self.catalog.for_cis('00000001', snapshot_id='first', include_failures=True), old)
        with closing(sqlite3.connect(self.database)) as connection:
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("UPDATE bdpm_rcp_association SET cis='00000002'")
