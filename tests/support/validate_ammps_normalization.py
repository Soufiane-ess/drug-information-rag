"""Read-only ingredient/strength validation and complete-source dosage profiling.

Never normalize on validation: stored projections are compared with the pure
parser. Raw dosage shapes are lexical profiles, not extra parsing rules.
"""

from collections import Counter, defaultdict
from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import sqlite3
from typing import TypedDict

from drug_data_sync.ammps.normalization import normalize_ingredients


SNAPSHOT = '20261026T153850.328275Z'
SOURCE_TABLES = ('ammps_snapshot', 'ammps_drug', 'ammps_withdrawn_drug',
                 'ammps_generic_group', 'ammps_generic_drug')


class Drug(TypedDict):
    id: int
    name: str | None
    active_ingredient: str | None
    dosage: str | None
    source_page: int
    source_html_id: str


class Coverage(TypedDict):
    drugs: int
    ingredient_rows: int
    parsed_drugs: int
    missing_drugs: int
    unresolved_drugs: int
    parsed_rows: int
    missing_rows: int
    unresolved_rows: int


def source_fingerprints(database: Path) -> dict[str, str]:
    """Include raw row values AND original table DDL, across all snapshots."""
    with closing(sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True)) as connection:
        connection.execute('BEGIN')
        result: dict[str, str] = {}
        for table in SOURCE_TABLES:
            schema = connection.execute('SELECT sql FROM sqlite_master WHERE name=?', (table,)).fetchone()
            rows = connection.execute(f'SELECT * FROM {table} ORDER BY id').fetchall()
            result[table] = hashlib.sha256(json.dumps([schema, rows], ensure_ascii=False).encode()).hexdigest()
        return result


def shape(dosage: str | None) -> str | None:
    return None if dosage is None else re.sub(r'[0-9]+(?:[.,][0-9]+)?', '#', ' '.join(dosage.split()))


def validate(database: Path, snapshot: str) -> dict[str, object]:
    with closing(sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True)) as connection:
        connection.execute('PRAGMA query_only=ON')
        connection.execute('BEGIN')
        raw: list[tuple[int, str, str | None, str | None, int, str]] = connection.execute('''SELECT id, name,
            active_ingredient, dosage, source_page, source_html_id FROM ammps_drug
            WHERE snapshot_id=? ORDER BY id''', (snapshot,)).fetchall()
        if connection.execute('SELECT 1 FROM ammps_snapshot WHERE id=?', (snapshot,)).fetchone() is None:
            raise ValueError(f'Snapshot not found: {snapshot}')
        drugs: list[Drug] = [dict(id=r[0], name=r[1], active_ingredient=r[2], dosage=r[3],
                                 source_page=r[4], source_html_id=r[5]) for r in raw]
        stored: list[tuple[object, ...]] = connection.execute('''SELECT n.*
            FROM ammps_active_ingredient_normalized n JOIN ammps_drug d ON d.id=n.ammps_drug_id
            WHERE d.snapshot_id=? ORDER BY n.ammps_drug_id,n.position''', (snapshot,)).fetchall()
        expected: list[tuple[object, ...]] = []
        coverage: dict[int, Coverage] = {}
        statuses: Counter[str] = Counter()
        drug_statuses: Counter[str] = Counter()
        unresolved: Counter[str | None] = Counter()
        unresolved_shapes: Counter[str | None] = Counter()
        unresolved_examples: list[Drug] = []
        malformed_ingredients: list[Drug] = []
        dosage_shapes: Counter[tuple[int, str | None]] = Counter()
        dosage_examples: dict[tuple[int, str | None], list[Drug]] = defaultdict(list)
        for drug in drugs:
            rows = normalize_ingredients(drug['active_ingredient'], drug['dosage'])
            count = len(rows)
            entry = coverage.setdefault(count, dict(drugs=0, ingredient_rows=0, parsed_drugs=0,
                missing_drugs=0, unresolved_drugs=0, parsed_rows=0, missing_rows=0, unresolved_rows=0))
            entry['drugs'] += 1
            entry['ingredient_rows'] += count
            status = rows[0].strength.strength_status if rows else 'NO_INGREDIENT'
            drug_statuses[status] += 1
            if status == 'PARSED': entry['parsed_drugs'] += 1
            elif status == 'MISSING': entry['missing_drugs'] += 1
            elif status == 'UNRESOLVED': entry['unresolved_drugs'] += 1
            for row in rows:
                expected.append((drug['id'], row.position, row.ingredient_raw, row.ingredient_key, *row.strength))
                statuses[row.strength.strength_status] += 1
                if row.strength.strength_status == 'PARSED': entry['parsed_rows'] += 1
                elif row.strength.strength_status == 'MISSING': entry['missing_rows'] += 1
                else: entry['unresolved_rows'] += 1
            key = (count, shape(drug['dosage']))
            dosage_shapes[key] += 1
            if len(dosage_examples[key]) < 3: dosage_examples[key].append(drug)
            if status == 'UNRESOLVED':
                unresolved[drug['dosage']] += 1
                unresolved_shapes[shape(drug['dosage'])] += 1
                unresolved_examples.append(drug)
            if drug['active_ingredient'] and any(not part.strip() for part in drug['active_ingredient'].split('//')):
                malformed_ingredients.append(drug)
        actual_map = {(r[0], r[1]):r for r in stored}
        expected_map = {(r[0], r[1]):r for r in expected}
        mismatches = sum(actual_map.get(key) != expected_map.get(key) for key in actual_map.keys() | expected_map.keys())
        return {
            'snapshot_id': snapshot, 'drugs': len(drugs), 'ingredient_rows': len(stored),
            'ingredient_counts_and_coverage': {str(k):coverage[k] for k in sorted(coverage)},
            'strength_statuses': dict(statuses), 'drug_statuses': dict(drug_statuses),
            'projection_mismatches': mismatches,
            'foreign_key_violations': connection.execute('PRAGMA foreign_key_check').fetchall(),
            'integrity_check': connection.execute('PRAGMA integrity_check').fetchall(),
            'most_frequent_unresolved_dosages': [{'dosage':k,'drugs':v} for k,v in unresolved.most_common(30)],
            'most_frequent_unresolved_shapes': [{'shape':k,'drugs':v} for k,v in unresolved_shapes.most_common(25)],
            'unresolved_examples': unresolved_examples,
            'empty_ingredient_slot_examples': malformed_ingredients,
            'complete_dosage_pattern_profile': [
                {'ingredient_count':n,'shape':s,'drugs':c,'examples':dosage_examples[(n,s)]}
                for (n,s),c in dosage_shapes.most_common()],
            'normalized_rows_sha256': hashlib.sha256(json.dumps(stored,ensure_ascii=False).encode()).hexdigest(),
        }
