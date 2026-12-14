"""Minimal working projection; no dosage, form, salt or SA/FT interpretation."""

from collections import Counter
from contextlib import closing
from pathlib import Path
import re
import sqlite3
from typing import NamedTuple

from drug_data_sync.ammps.normalization import ingredient_key
from drug_data_sync.bdpm.importer import create_schema


class NormalizationSummary(NamedTuple):
    snapshot_id: str
    rows: int
    unexpected_composition_types: dict[str, int]


def normalize_snapshot(database_path: Path, snapshot_id: str) -> NormalizationSummary:
    # Like AMMPS normalization, require existing source data and explicit version.
    with closing(sqlite3.connect(database_path.resolve().as_uri() + '?mode=rw', uri=True)) as connection:
        connection.execute('PRAGMA foreign_keys = ON')
        with connection:
            connection.execute('BEGIN')
            if connection.execute('SELECT 1 FROM bdpm_snapshot WHERE id=?', (snapshot_id,)).fetchone() is None:
                raise ValueError(f'Snapshot not found: {snapshot_id}')
            create_schema(connection)
            connection.execute('''CREATE TABLE IF NOT EXISTS bdpm_compositions (
                id INTEGER PRIMARY KEY REFERENCES bdpm_cis_compo_raw(id) ON DELETE CASCADE,
                cis TEXT NOT NULL CHECK(length(cis) > 0),
                substance_key TEXT NOT NULL CHECK(length(substance_key) > 0),
                composition_type TEXT NOT NULL,
                component_number INTEGER NOT NULL
                    CHECK(typeof(component_number) = 'integer' AND component_number > 0)
            )''')
            # RAW snapshot/CIS lookup is indexed by create_schema; index working keys here.
            # Indexes only: the five-column working projection remains unchanged.
            connection.execute('''CREATE INDEX IF NOT EXISTS bdpm_compositions_key_type_cis
                ON bdpm_compositions(substance_key, composition_type, cis)''')
            connection.execute('''DELETE FROM bdpm_compositions WHERE id IN
                (SELECT id FROM bdpm_cis_compo_raw WHERE snapshot_id=?)''', (snapshot_id,))
            rows: list[tuple[int, str, str, str, str]] = connection.execute('''
                SELECT id, cis, substance, composition_type, component_number
                FROM bdpm_cis_compo_raw WHERE snapshot_id=? ORDER BY id''', (snapshot_id,)).fetchall()
            unexpected: Counter[str] = Counter()
            for row_id, cis, substance, composition_type, raw_component in rows:
                normalized_substance = ingredient_key(substance)
                if not cis.strip() or not normalized_substance:
                    raise ValueError(f'RAW ID {row_id}: CIS and substance must not be blank')
                component = raw_component.strip()
                if (not re.fullmatch(r'[0-9]+', component)
                        or not 0 < int(component) <= 2**63 - 1):
                    raise ValueError(f'RAW ID {row_id}: invalid positive component number {raw_component!r}')
                # Unknown labels are retained exactly and reported, never reclassified.
                if composition_type not in {'SA', 'FT'}:
                    unexpected[composition_type] += 1
                connection.execute('INSERT INTO bdpm_compositions VALUES (?, ?, ?, ?, ?)',
                                   (row_id, cis, normalized_substance, composition_type, int(component)))
            if connection.execute('PRAGMA foreign_key_check').fetchall():
                raise ValueError('Foreign-key integrity failure')
    return NormalizationSummary(snapshot_id, len(rows), dict(sorted(unexpected.items())))
