"""Offline source-preservation, hierarchy and atomic snapshot import tests."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from bs4 import BeautifulSoup

from drug_data_sync.ammps.importer import (
    TABLE_FIELDS, document_url, import_snapshot, parse_generics,
    parse_medicines, parse_withdrawn,
)

FIXTURES = Path(__file__).parent / 'fixtures' / 'ammps'
BASE_URL = 'https://www.ammps.gov.ma/source'


def fixture(source):
    return BeautifulSoup((FIXTURES / f'{source}.html').read_text(), 'html.parser')


class ParsingTests(unittest.TestCase):
    def test_medicine_source_text(self):
        record = parse_medicines(fixture('medicines'), BASE_URL)[0]
        self.assertEqual(record['dosage'], '250 MBQ   /    ML')
        self.assertEqual(record['ppv'], '1.234.50 DH')
        self.assertEqual(record['pp_gn'], 'RX')
        self.assertEqual(record['source_html_id'], 'medicamentModal101')
        self.assertIsNone(record['document_url'])

    def test_blank_missing_dash_and_unusual_values(self):
        soup = fixture('medicines')
        items = {item.select_one('.ammps-modal-label').get_text(): item
                 for item in soup.select('.ammps-modal-item')}
        items['PP / GN'].select_one('.ammps-modal-value').string = ''
        items['TVA'].decompose()
        items['PFHT'].select_one('.ammps-modal-value').string = '-'
        items['PH'].select_one('.ammps-modal-value').string = 'SANSPH DH  /  ?'
        result = parse_medicines(soup, BASE_URL)[0]
        self.assertEqual(result['pp_gn'], '')
        self.assertIsNone(result['tva'])
        self.assertEqual(result['pfht'], '-')
        self.assertEqual(result['ph'], 'SANSPH DH  /  ?')

    def test_withdrawn_details_and_disabled_document(self):
        record = parse_withdrawn(fixture('withdrawn'), BASE_URL)[0]
        self.assertEqual(record['name'], 'EXEMPLE-B')
        self.assertEqual(record['dosage'], '20   MG')
        self.assertEqual(record['naf_code'], '-')
        self.assertEqual(record['ppv'], '81.20')
        self.assertEqual(record['commercialization_status'], 'Retiré du Marché')
        self.assertIsNone(record['document_url'])

    def test_real_document_links_only(self):
        cases = [('<a href="javascript:void(0)">RCP</a>', None),
                 ('<a href="#">RCP</a>', None),
                 ('<a href="/rcp.pdf" aria-disabled="true">RCP</a>', None),
                 ('<a href="/rcp.pdf" class="disabled-rcp-btn">RCP</a>', None),
                 ('<a href="/rcp.pdf">RCP</a>', 'https://www.ammps.gov.ma/rcp.pdf'),
                 ('<a href="mailto:test@example.com">RCP</a>', None)]
        for html, expected in cases:
            with self.subTest(html=html):
                soup = BeautifulSoup(f'<div>{html}</div>', 'html.parser')
                self.assertEqual(document_url(soup.div, BASE_URL), expected)
        soup = BeautifulSoup('<div><a href="/a.pdf">A</a><a href="/b.pdf">B</a></div>', 'html.parser')
        with self.assertRaisesRegex(ValueError, 'Multiple document'):
            document_url(soup.div, BASE_URL)

    def test_document_links_from_both_sources(self):
        soup = fixture('medicines')
        value = soup.select('.ammps-modal-value')[-1]
        value.clear()
        anchor = soup.new_tag('a', href='/uploads/rcp/source.pdf')
        anchor.string = 'Télécharger RCP'
        value.append(anchor)
        self.assertEqual(parse_medicines(soup, BASE_URL)[0]['document_url'],
                         'https://www.ammps.gov.ma/uploads/rcp/source.pdf')
        soup = fixture('withdrawn')
        anchor = soup.select_one('a')
        anchor.attrs = {'href': '/uploads/naf/source.pdf'}
        self.assertEqual(parse_withdrawn(soup, BASE_URL)[0]['document_url'],
                         'https://www.ammps.gov.ma/uploads/naf/source.pdf')

    def test_generic_hierarchy(self):
        soup = fixture('generics')
        groups, cards = parse_generics(soup)
        self.assertEqual(cards, 2)
        self.assertGreater(len(groups), cards)
        self.assertEqual(groups[0]['active_ingredient'], '')
        self.assertEqual(groups[0]['administration_route'], 'ORALE')
        self.assertEqual(len(groups[0]['drugs']), 3)
        self.assertEqual(groups[0]['drugs'][0]['ean13'], '0000000000001')
        self.assertTrue(groups[0]['generic_group'].startswith('SUBSTANCE C'))
        self.assertEqual(sum(len(g['drugs']) for g in groups), len(soup.select('tbody tr')))

    def test_generic_unusual_values_and_empty_group(self):
        soup = fixture('generics')
        first = soup.select_one('tbody tr')
        for cell, value in zip(first.select('td'), ['Groupe gén', '-', '', '00123456789012']):
            cell.clear(); cell.append(value)
        groups, _ = parse_generics(soup)
        self.assertEqual(groups[0]['drugs'][0], {
            'type': 'Groupe gén', 'pharmaceutical_specialty': '-', 'epi': '',
            'ean13': '00123456789012'})
        soup.select_one('tbody').clear()
        self.assertEqual(parse_generics(soup)[0][0]['drugs'], [])

    def test_missing_and_blank_generic_route_and_substance(self):
        soup = fixture('generics')
        soup.select_one('.rmmg-route').decompose()
        soup.select_one('.rmmg-substance-title').decompose()
        group = parse_generics(soup)[0][0]
        self.assertIsNone(group['administration_route'])
        self.assertIsNone(group['active_ingredient'])
        soup = fixture('generics')
        route = soup.select_one('.rmmg-route')
        label = route.select_one('strong').extract()
        route.clear()
        route.append(label)
        self.assertEqual(parse_generics(soup)[0][0]['administration_route'], '')

    def test_unknown_fields_and_orphan_modals_fail(self):
        soup = fixture('medicines')
        soup.select_one('.ammps-modal-label').string = 'Unexpected field'
        with self.assertRaisesRegex(ValueError, 'Unmapped'):
            parse_medicines(soup, BASE_URL)
        soup = fixture('withdrawn')
        soup.select_one('.medicament-card').decompose()
        with self.assertRaisesRegex(ValueError, 'Unmapped withdrawn modals'):
            parse_withdrawn(soup, BASE_URL)
        soup = fixture('generics')
        soup.select_one('th').string = 'Unexpected field'
        with self.assertRaisesRegex(ValueError, 'headers'):
            parse_generics(soup)

    def test_conflicting_repeated_values_fail(self):
        soup = fixture('medicines')
        soup.select_one('tbody > tr').select('td')[3].string = 'DIFFERENT'
        with self.assertRaisesRegex(ValueError, 'Conflicting'):
            parse_medicines(soup, BASE_URL)


class ImportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.snapshot = self.root / 'snapshot'
        self.snapshot.mkdir()
        self.database = self.root / 'ammps.sqlite'
        self.manifest = {'version': 2, 'snapshot_id': 'snapshot',
                         'created_at': '2026-10-26T15:38:50Z',
                         'status': 'complete', 'sources': {}}
        for source in ('medicines', 'generics', 'withdrawn'):
            body = (FIXTURES / f'{source}.html').read_bytes()
            directory = self.snapshot / source
            directory.mkdir()
            (directory / 'page-0001.html').write_bytes(body)
            total = 2 if source == 'generics' else 1
            self.manifest['sources'][source] = {
                'url': BASE_URL, 'status': 'complete', 'expected_page_count': 1,
                'downloaded_page_count': 1, 'reported_total_count': total,
                'missing_page_ranges': [], 'failed_pages': {},
                'pages': {'1': {'encoding': 'utf-8', 'size_bytes': len(body),
                                 'sha256': hashlib.sha256(body).hexdigest()}}}
        self.save_manifest()

    def save_manifest(self):
        (self.snapshot / 'manifest.json').write_text(json.dumps(self.manifest))

    def database_rows(self):
        with closing(sqlite3.connect(self.database)) as connection, connection:
            return {table: connection.execute(f'SELECT * FROM {table} ORDER BY id').fetchall()
                    for table in ['ammps_snapshot', *TABLE_FIELDS]}

    def test_complete_import_report_schema_and_idempotent_rerun(self):
        report = import_snapshot(self.snapshot, self.database)
        before = self.database_rows()
        self.assertEqual(import_snapshot(self.snapshot, self.database), report)
        self.assertEqual(self.database_rows(), before)
        self.assertEqual(report['tables']['ammps_snapshot']['rows'], 1)
        self.assertEqual(report['tables']['ammps_drug']['rows'], 1)
        self.assertEqual(report['tables']['ammps_withdrawn_drug']['rows'], 1)
        self.assertEqual(report['tables']['ammps_drug']['distinct_source_html_ids'], 1)
        self.assertEqual(report['foreign_key_violations'], [])
        self.assertEqual(report['unmapped_records'], 0)
        for page in report['pages'].values():
            self.assertEqual(page, {'expected': 1, 'represented': 1, 'missing': []})
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute('PRAGMA foreign_keys = ON')
            for table, fields in TABLE_FIELDS.items():
                columns = dict((row[1], row[2]) for row in connection.execute(f'PRAGMA table_info({table})'))
                self.assertEqual(set(columns), {'id', *fields})
                for field in fields:
                    self.assertEqual(columns[field], 'INTEGER' if field in ('source_page', 'generic_group_id') else 'TEXT')
                self.assertEqual(len(connection.execute(f'PRAGMA foreign_key_list({table})').fetchall()), 1)
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute('INSERT INTO ammps_generic_drug (generic_group_id) VALUES (-1)')

    def test_failure_during_replacement_rolls_back_all_tables(self):
        import_snapshot(self.snapshot, self.database)
        before = self.database_rows()
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute('''CREATE TRIGGER fail_member BEFORE INSERT ON ammps_generic_drug
                BEGIN SELECT RAISE(ABORT, 'controlled failure'); END''')
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'controlled failure'):
            import_snapshot(self.snapshot, self.database)
        self.assertEqual(self.database_rows(), before)
        with closing(sqlite3.connect(self.database)) as connection, connection:
            self.assertEqual(connection.execute('PRAGMA foreign_key_check').fetchall(), [])

    def test_corruption_and_incomplete_manifest_rejected_without_data_loss(self):
        import_snapshot(self.snapshot, self.database)
        before = self.database_rows()
        path = self.snapshot / 'withdrawn/page-0001.html'
        body = path.read_bytes()
        path.write_bytes(body.replace(b'EXEMPLE-B', b'XCCUPRIL'))
        with self.assertRaisesRegex(ValueError, 'Corrupt snapshot'):
            import_snapshot(self.snapshot, self.database)
        self.assertEqual(self.database_rows(), before)
        path.write_bytes(body)
        self.manifest['sources']['generics']['pages'] = {}
        self.save_manifest()
        with self.assertRaisesRegex(ValueError, 'Incomplete source'):
            import_snapshot(self.snapshot, self.database)
        self.assertEqual(self.database_rows(), before)

    def test_advertised_count_mismatch_rolls_back(self):
        self.manifest['sources']['withdrawn']['reported_total_count'] = 2
        self.save_manifest()
        with self.assertRaisesRegex(ValueError, 'parsed 1, advertised 2'):
            import_snapshot(self.snapshot, self.database)
        with closing(sqlite3.connect(self.database)) as connection, connection:
            self.assertEqual(connection.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall(), [])

    def test_other_snapshot_is_preserved_and_rerun_ids_stable(self):
        import_snapshot(self.snapshot, self.database)
        first = self.database_rows()
        self.manifest['snapshot_id'] = 'second'
        self.save_manifest()
        import_snapshot(self.snapshot, self.database)
        combined = self.database_rows()
        self.manifest['snapshot_id'] = 'snapshot'
        self.save_manifest()
        import_snapshot(self.snapshot, self.database)
        self.assertEqual(self.database_rows(), combined)
        self.assertEqual(len(combined['ammps_drug']), 2 * len(first['ammps_drug']))


if __name__ == '__main__':
    unittest.main()
