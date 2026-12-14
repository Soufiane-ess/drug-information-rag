"""Faithful, offline extraction of an AMMPS HTML snapshot into SQLite."""

from collections.abc import Iterator, Mapping
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
from typing import NotRequired, TypedDict
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup, Tag

from drug_data_sync.ammps.downloader import SnapshotManifest


SourceRecord = dict[str, str | None]
SQLiteValue = str | int | None


class GenericGroup(TypedDict):
    active_ingredient: str | None
    generic_group: str
    administration_route: str | None
    drugs: list[SourceRecord]


class TableReport(TypedDict):
    rows: int
    fields: dict[str, dict[str, int]]
    distinct_source_html_ids: NotRequired[int]
    document_urls: NotRequired[int]


class PageReport(TypedDict):
    expected: int
    represented: int
    missing: list[int]


class SnapshotImportReport(TypedDict):
    snapshot_id: str
    tables: dict[str, TableReport]
    pages: dict[str, PageReport]
    foreign_key_violations: list[tuple[str, int | None, str, int]]
    unmapped_records: int


DRUG_FIELDS = {
    'Statut AMM': 'amm_status',
    'Statut commercialisation': 'commercialization_status',
    'Présentation': 'presentation',
    'PP / GN': 'pp_gn',
    'Substance active': 'active_ingredient',
    'Classe thérapeutique': 'therapeutic_class',
    'EPI': 'epi', 'PPV': 'ppv', 'PH': 'ph', 'PFHT': 'pfht', 'TVA': 'tva',
}
WITHDRAWN_FIELDS = {
    'Substance active :': 'active_ingredient', 'EPI :': 'epi',
    'Dosage :': 'dosage', 'Forme :': 'forme', 'Présentation :': 'presentation',
    'Classe thérapeutique :': 'therapeutic_class',
    'Statut commercialisation :': 'commercialization_status',
    'PPV :': 'ppv', 'PH :': 'ph', 'Code NAF :': 'naf_code',
}
TABLE_FIELDS = {
    'ammps_drug': ['snapshot_id', 'name', 'dosage', 'forme', *DRUG_FIELDS.values(),
                   'source_page', 'source_html_id', 'document_url'],
    'ammps_withdrawn_drug': ['snapshot_id', 'name', *WITHDRAWN_FIELDS.values(),
                             'source_page', 'source_html_id', 'document_url'],
    'ammps_generic_group': ['snapshot_id', 'active_ingredient', 'generic_group',
                            'administration_route', 'source_page'],
    'ammps_generic_drug': ['generic_group_id', 'type', 'pharmaceutical_specialty',
                           'epi', 'ean13'],
}
MEDICINE_HEADERS = ['Spécialité', 'Dosage', 'Forme', 'Substance active',
                    'Classe thérapeutique', 'EPI', 'Statut commercialisation', 'Détail']
GENERIC_HEADERS = ['Type', 'Spécialité pharmaceutique', 'EPI', 'EAN 13']


def text(element: Tag | None) -> str | None:
    """Remove surrounding HTML layout whitespace only; preserve internal text."""
    return None if element is None else element.get_text().strip()


def after_label(label: Tag) -> str:
    """Extract a labelled value without changing its pharmaceutical text."""
    parent = label.parent
    if not isinstance(parent, Tag):
        raise ValueError('Label has no value container')
    value = parent.get_text().strip()
    prefix = label.get_text().strip()
    if not value.startswith(prefix):
        raise ValueError(f'Unexpected label structure: {prefix!r}')
    return value[len(prefix):].strip()


def document_url(container: Tag, source_url: str) -> str | None:
    urls: set[str] = set()
    for anchor in container.select('a'):
        href = str(anchor.get('href', '')).strip()
        classes = anchor.get_attribute_list('class')
        if (anchor.get('aria-disabled') == 'true' or anchor.has_attr('disabled')
                or any('disabled' in cls for cls in classes)
                or not href or href.startswith('#')):
            continue
        url = urljoin(source_url, href)
        if urlsplit(url).scheme in ('https', 'http') and urlsplit(url).netloc:
            urls.add(url)
    if len(urls) > 1:
        raise ValueError(f'Multiple document links cannot fit document_url: {sorted(urls)}')
    return next(iter(urls), None)


def html_id(element: Tag) -> str:
    value = element.get('id')
    if not isinstance(value, str):
        raise ValueError('Missing or non-string modal HTML id')
    return value


def modal_for(soup: BeautifulSoup, record: Tag, used: set[str]) -> Tag:
    target = record.get('data-bs-target')
    if not isinstance(target, str) or not target.startswith('#'):
        raise ValueError('Missing record/modal association')
    html_id = target[1:]
    matches = soup.find_all(id=html_id)
    if len(matches) != 1 or html_id in used:
        raise ValueError(f'Missing, repeated or reused modal: {html_id}')
    used.add(html_id)
    return matches[0]


def check_equal(field: str, listing: str | None, detail: str | None) -> None:
    if listing is not None and detail is not None and listing != detail:
        raise ValueError(f'Conflicting listing/detail {field}: {listing!r} / {detail!r}')


def parse_medicines(soup: BeautifulSoup, source_url: str) -> list[SourceRecord]:
    table = soup.select_one('#medicamentsTable')
    if table is None or [text(h) for h in table.select('thead th')] != MEDICINE_HEADERS:
        raise ValueError('Unexpected medicines table/headers')
    records: list[SourceRecord] = []
    used: set[str] = set()
    for row in table.select('tbody > tr'):
        cells = row.find_all('td', recursive=False)
        if len(cells) != 8:
            raise ValueError('Unexpected medicine column count')
        button = cells[-1].select_one('[data-bs-target]')
        if button is None:
            raise ValueError('Medicine has no detail target')
        modal = modal_for(soup, button, used)
        record: SourceRecord = dict.fromkeys(DRUG_FIELDS.values())
        record.update(zip(['name', 'dosage', 'forme'], map(text, cells[:3])))
        seen: set[str] = set()
        for item in modal.select('.ammps-modal-item'):
            label = text(item.select_one('.ammps-modal-label'))
            if label is None or label not in {*DRUG_FIELDS, 'Lien RCP / NAF'} or label in seen:
                raise ValueError(f'Unmapped/repeated medicine field: {label!r}')
            seen.add(label)
            if label in DRUG_FIELDS:
                record[DRUG_FIELDS[label]] = text(item.select_one('.ammps-modal-value'))
        check_equal('name', record['name'], text(modal.select_one('.modal-title')))
        for index, field in [(3, 'active_ingredient'), (4, 'therapeutic_class'),
                             (5, 'epi'), (6, 'commercialization_status')]:
            check_equal(field, text(cells[index]), record[field])
        record['source_html_id'] = html_id(modal)
        record['document_url'] = document_url(modal, source_url)
        records.append(record)
    if used != {html_id(m) for m in soup.select('.modal')}:
        raise ValueError('Unmapped medicine modals')
    return records


def parse_withdrawn(soup: BeautifulSoup, source_url: str) -> list[SourceRecord]:
    records: list[SourceRecord] = []
    used: set[str] = set()
    for card in soup.select('.medicament-card'):
        modal = modal_for(soup, card, used)
        record: SourceRecord = dict.fromkeys(WITHDRAWN_FIELDS.values())
        record['name'] = text(card.select_one('.medicament-title'))
        seen: set[str] = set()
        for item in modal.select('.medicament-detail-item'):
            label = item.select_one('strong')
            key = text(label)
            if label is None or key is None or key not in WITHDRAWN_FIELDS or key in seen:
                raise ValueError(f'Unmapped/repeated withdrawn field: {key!r}')
            seen.add(key)
            record[WITHDRAWN_FIELDS[key]] = after_label(label)
        check_equal('name', record['name'], text(modal.select_one('.medicament-modal-title')))
        for label in card.select('.medicament-mini-line strong'):
            key = text(label)
            if key is None or key not in WITHDRAWN_FIELDS:
                raise ValueError(f'Unmapped withdrawn listing field: {key!r}')
            check_equal(key, after_label(label), record[WITHDRAWN_FIELDS[key]])
        check_equal('forme', text(card.select_one('.medicament-forme')), record['forme'])
        check_equal('status', text(card.select_one('.status-pill')),
                    record['commercialization_status'])
        record['source_html_id'] = html_id(modal)
        record['document_url'] = document_url(modal, source_url)
        records.append(record)
    if used != {html_id(m) for m in soup.select('.modal')}:
        raise ValueError('Unmapped withdrawn modals')
    return records


def parse_generics(soup: BeautifulSoup) -> tuple[list[GenericGroup], int]:
    groups: list[GenericGroup] = []
    cards = soup.select('.rmmg-substance-card')
    for card in cards:
        active = text(card.select_one('.rmmg-substance-title'))
        current: GenericGroup | None = None
        has_table = False
        for child in card.find_all(recursive=False):
            classes = child.get_attribute_list('class')
            if 'rmmg-substance-title' in classes:
                continue
            if 'rmmg-group-title' in classes:
                if current is not None and not has_table:
                    raise ValueError('Generic group without member table')
                title = text(child)
                prefix = 'Groupe générique :'
                if title is None or not title.startswith(prefix):
                    raise ValueError(f'Unexpected generic group label: {title!r}')
                current = {'active_ingredient': active,
                           'generic_group': title[len(prefix):].strip(),
                           'administration_route': None, 'drugs': []}
                groups.append(current)
                has_table = False
            elif 'rmmg-route' in classes:
                label = child.select_one('strong')
                if (current is None or label is None
                        or text(label) != 'Voie d’administration :'
                        or current['administration_route'] is not None or has_table):
                    raise ValueError('Unexpected generic route structure')
                current['administration_route'] = after_label(label)
            elif 'rmmg-table-wrap' in classes:
                tables = child.select('table')
                if current is None or has_table or len(tables) != 1:
                    raise ValueError('Unmapped generic member table')
                table = tables[0]
                if [text(h) for h in table.select('thead th')] != GENERIC_HEADERS:
                    raise ValueError('Unexpected generic member headers')
                for row in table.select('tbody > tr'):
                    cells = row.find_all('td', recursive=False)
                    if len(cells) != 4:
                        raise ValueError('Unexpected generic member columns')
                    current['drugs'].append(dict(zip(
                        ['type', 'pharmaceutical_specialty', 'epi', 'ean13'], map(text, cells))))
                has_table = True
            else:
                raise ValueError(f'Unmapped generic card child: {child.name} {classes}')
        if current is None or not has_table:
            raise ValueError('Unmapped generic substance/group')
    return groups, len(cards)


def create_schema(connection: sqlite3.Connection) -> None:
    connection.execute('''CREATE TABLE IF NOT EXISTS ammps_snapshot (
        id TEXT PRIMARY KEY, created_at TEXT, source_path TEXT)''')
    for table, fields in TABLE_FIELDS.items():
        columns = ['id INTEGER PRIMARY KEY']
        for field in fields:
            if field == 'snapshot_id':
                columns.append('snapshot_id TEXT REFERENCES ammps_snapshot(id)')
            elif field == 'generic_group_id':
                columns.append('generic_group_id INTEGER REFERENCES ammps_generic_group(id)')
            else:
                columns.append(f'{field} {"INTEGER" if field == "source_page" else "TEXT"}')
        connection.execute(f'CREATE TABLE IF NOT EXISTS {table} ({", ".join(columns)})')


def import_snapshot(snapshot_path: Path, database_path: Path) -> SnapshotImportReport:
    snapshot_path = snapshot_path.resolve()
    manifest: SnapshotManifest = json.loads((snapshot_path / 'manifest.json').read_text())
    if manifest.get('version') != 2 or manifest.get('status') != 'complete':
        raise ValueError('A complete V2 snapshot is required')
    if set(manifest['sources']) != {'medicines', 'generics', 'withdrawn'}:
        raise ValueError('Unexpected snapshot sources')
    snapshot_id = manifest['snapshot_id']
    database_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(database_path)) as connection:
        connection.execute('PRAGMA foreign_keys = ON')
        with connection:
            # Include DDL and replacement in the same explicit transaction.
            connection.execute('BEGIN')
            create_schema(connection)
            old_ids: dict[str, Iterator[int]] = {}
            next_ids: dict[str, int] = {}
            for table in TABLE_FIELDS:
                where = ('generic_group_id IN (SELECT id FROM ammps_generic_group WHERE snapshot_id = ?)'
                         if table == 'ammps_generic_drug' else 'snapshot_id = ?')
                old_ids[table] = iter(r[0] for r in connection.execute(
                    f'SELECT id FROM {table} WHERE {where} ORDER BY id', (snapshot_id,)).fetchall())
                next_ids[table] = connection.execute(
                    f'SELECT COALESCE(MAX(id), 0) + 1 FROM {table}').fetchone()[0]
            connection.execute('''DELETE FROM ammps_generic_drug WHERE generic_group_id IN
                (SELECT id FROM ammps_generic_group WHERE snapshot_id = ?)''', (snapshot_id,))
            for table in ('ammps_generic_group', 'ammps_drug', 'ammps_withdrawn_drug'):
                connection.execute(f'DELETE FROM {table} WHERE snapshot_id = ?', (snapshot_id,))
            connection.execute('''INSERT INTO ammps_snapshot VALUES (?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET created_at=excluded.created_at,
                source_path=excluded.source_path''',
                (snapshot_id, manifest['created_at'], str(snapshot_path)))

            def insert(table: str, record: Mapping[str, SQLiteValue]) -> int:
                row_id = next(old_ids[table], None)
                if row_id is None:
                    row_id = next_ids[table]
                    next_ids[table] += 1
                fields = TABLE_FIELDS[table]
                connection.execute(
                    f'INSERT INTO {table} (id, {", ".join(fields)}) '
                    f'VALUES ({", ".join("?" for _ in range(len(fields) + 1))})',
                    [row_id, *(record.get(field) for field in fields)])
                return row_id

            for source_name, source in manifest['sources'].items():
                expected = source['expected_page_count']
                if (expected is None or source['status'] != 'complete' or source['missing_page_ranges']
                        or source['failed_pages'] or source['downloaded_page_count'] != expected
                        or set(source['pages']) != {str(p) for p in range(1, expected + 1)}):
                    raise ValueError(f'Incomplete source: {source_name}')
                source_records = 0
                for page in range(1, expected + 1):
                    path = snapshot_path / source_name / f'page-{page:04d}.html'
                    metadata = source['pages'][str(page)]
                    body = path.read_bytes()
                    if (len(body) != metadata['size_bytes']
                            or hashlib.sha256(body).hexdigest() != metadata['sha256']):
                        raise ValueError(f'Corrupt snapshot page: {path}')
                    soup = BeautifulSoup(body, 'html.parser', from_encoding=metadata['encoding'])
                    try:
                        if source_name == 'generics':
                            groups, card_count = parse_generics(soup)
                            source_records += card_count
                            for group in groups:
                                group_id = insert('ammps_generic_group',
                                    {'active_ingredient': group['active_ingredient'],
                                     'generic_group': group['generic_group'],
                                     'administration_route': group['administration_route'],
                                     'snapshot_id': snapshot_id, 'source_page': page})
                                for drug in group['drugs']:
                                    insert('ammps_generic_drug', dict(drug, generic_group_id=group_id))
                        else:
                            parser = parse_medicines if source_name == 'medicines' else parse_withdrawn
                            records = parser(soup, source['url'])
                            source_records += len(records)
                            table = 'ammps_drug' if source_name == 'medicines' else 'ammps_withdrawn_drug'
                            for record in records:
                                insert(table, dict(record, snapshot_id=snapshot_id, source_page=page))
                    except ValueError as error:
                        raise ValueError(f'{source_name} page {page}: {error}') from error
                if source_records != source['reported_total_count']:
                    raise ValueError(f'{source_name}: parsed {source_records}, '
                                     f'advertised {source["reported_total_count"]}')
            if connection.execute('PRAGMA foreign_key_check').fetchall():
                raise ValueError('Foreign-key integrity failure')
        return validation_report(connection, snapshot_id, manifest)


def validation_report(connection: sqlite3.Connection, snapshot_id: str, manifest: SnapshotManifest) -> SnapshotImportReport:
    report: SnapshotImportReport = {'snapshot_id': snapshot_id, 'tables': {}, 'pages': {},
              'foreign_key_violations': connection.execute('PRAGMA foreign_key_check').fetchall(),
              'unmapped_records': 0}
    for table, fields in {'ammps_snapshot': ['created_at', 'source_path'], **TABLE_FIELDS}.items():
        where = ('id = ?' if table == 'ammps_snapshot' else
                 'generic_group_id IN (SELECT id FROM ammps_generic_group WHERE snapshot_id = ?)'
                 if table == 'ammps_generic_drug' else 'snapshot_id = ?')
        rows: list[tuple[SQLiteValue, ...]] = connection.execute(
            f'SELECT * FROM {table} WHERE {where}', (snapshot_id,)).fetchall()
        columns: list[str] = [r[1] for r in connection.execute(f'PRAGMA table_info({table})')]
        records: list[dict[str, SQLiteValue]] = [dict(zip(columns, row)) for row in rows]
        summary: TableReport = {'rows': len(rows), 'fields': {}}
        for field in fields:
            if field in ('snapshot_id', 'generic_group_id', 'source_page'):
                continue
            values = [r[field] for r in records]
            summary['fields'][field] = {'null': values.count(None), 'blank': values.count(''),
                                       'dash': values.count('-')}
        if 'source_html_id' in fields:
            summary['distinct_source_html_ids'] = len({r['source_html_id'] for r in records
                                                        if r['source_html_id'] is not None})
            summary['document_urls'] = sum(r['document_url'] is not None for r in records)
        report['tables'][table] = summary
    for source, table in [('medicines', 'ammps_drug'), ('withdrawn', 'ammps_withdrawn_drug'),
                          ('generics', 'ammps_generic_group')]:
        pages: list[int] = [r[0] for r in connection.execute(
            f'SELECT DISTINCT source_page FROM {table} WHERE snapshot_id = ? ORDER BY source_page',
            (snapshot_id,))]
        expected = manifest['sources'][source]['expected_page_count']
        if expected is None:
            raise ValueError(f'Missing expected page count: {source}')
        report['pages'][source] = {'expected': expected, 'represented': len(pages),
                                  'missing': sorted(set(range(1, expected + 1)) - set(pages))}
    return report
