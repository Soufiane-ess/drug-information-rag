"""Read-only AMMPS form/presentation profiling and persisted-projection validation."""

from collections import Counter, defaultdict
from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import sqlite3
from typing import NamedTuple

from drug_data_sync.ammps.form_presentation import FORM_ALIASES, normalize_form, parse_presentation
from drug_data_sync.ammps.normalization import NUMBER, ingredient_key
from tests.support.validate_ammps_normalization import source_fingerprints


class Drug(NamedTuple):
    id: int
    name: str | None
    forme: str | None
    presentation: str | None
    source_page: int | None
    source_html_id: str | None


def protected_fingerprints(database: Path) -> dict[str, str]:
    result = source_fingerprints(database)
    with closing(sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True)) as connection:
        table = 'ammps_active_ingredient_normalized'
        schema = connection.execute('SELECT sql FROM sqlite_master WHERE name=?', (table,)).fetchone()
        rows = connection.execute(f'SELECT * FROM {table} ORDER BY ammps_drug_id,position').fetchall()
        result[table] = hashlib.sha256(json.dumps([schema,rows],ensure_ascii=False).encode()).hexdigest()
    return result


def validate(database: Path, snapshot: str) -> dict[str, object]:
    with closing(sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True)) as connection:
        connection.execute('PRAGMA query_only=ON')
        connection.execute('BEGIN')
        if connection.execute('SELECT 1 FROM ammps_snapshot WHERE id=?',(snapshot,)).fetchone() is None:
            raise ValueError(f'Snapshot not found: {snapshot}')
        raw: list[tuple[int,str | None,str | None,str | None,int | None,str | None]] = connection.execute(
            '''SELECT id,name,forme,presentation,source_page,source_html_id FROM ammps_drug
               WHERE snapshot_id=? ORDER BY id''',(snapshot,)).fetchall()
        drugs = [Drug(*row) for row in raw]
        actual_forms: list[tuple[object,...]] = connection.execute('''SELECT n.* FROM ammps_drug_form_normalized n
            JOIN ammps_drug d ON d.id=n.ammps_drug_id WHERE d.snapshot_id=? ORDER BY n.ammps_drug_id''',(snapshot,)).fetchall()
        actual_packs: list[tuple[object,...]] = connection.execute('''SELECT n.* FROM ammps_drug_presentation_normalized n
            JOIN ammps_drug d ON d.id=n.ammps_drug_id WHERE d.snapshot_id=? ORDER BY n.ammps_drug_id''',(snapshot,)).fetchall()
        expected_forms = [(d.id,*normalize_form(d.forme)) for d in drugs]
        expected_packs = [(d.id,*parse_presentation(d.presentation)) for d in drugs]
        form_map = {r[0]:r for r in actual_forms}
        pack_map = {r[0]:r for r in actual_packs}
        form_mismatches = sum(form_map.get(r[0]) != r for r in expected_forms)
        pack_mismatches = sum(pack_map.get(r[0]) != r for r in expected_packs)
        form_mismatches += len(form_map.keys() - {d.id for d in drugs})
        pack_mismatches += len(pack_map.keys() - {d.id for d in drugs})
        raw_forms: Counter[str | None] = Counter(d.forme for d in drugs)
        raw_presentations: Counter[str | None] = Counter(d.presentation for d in drugs)
        raw_by_key: dict[str | None, Counter[str | None]] = defaultdict(Counter)
        for value,count in raw_forms.items(): raw_by_key[normalize_form(value).form_key][value] += count
        key_counts = {key:sum(values.values()) for key,values in raw_by_key.items()}
        curated_counts = Counter(r[2] for r in actual_forms if r[2] is not None)
        statuses = Counter(str(r[-1]) for r in actual_packs)
        unresolved: Counter[str | None] = Counter()
        unresolved_shapes: Counter[str | None] = Counter()
        examples: list[dict[str,str | int | None]] = []
        for d in drugs:
            stored = pack_map.get(d.id)
            if stored is not None and stored[-1]=='UNRESOLVED':
                unresolved[d.presentation] += 1
                key = ingredient_key(d.presentation) if d.presentation is not None else None
                pattern = re.sub(NUMBER,'#',key) if key is not None else None
                unresolved_shapes[pattern] += 1
                examples.append(dict(id=d.id,name=d.name,presentation=d.presentation,
                                     source_page=d.source_page,source_html_id=d.source_html_id))
        return {
            'snapshot_id':snapshot, 'drugs':len(drugs),
            'form_rows':len(actual_forms), 'presentation_rows':len(actual_packs),
            'distinct_raw_forms':len(raw_forms),
            'distinct_form_keys':len([k for k in key_counts if k is not None]),
            'missing_form_rows':key_counts.get(None,0),
            'comparison_changed_rows':sum(count for raw,count in raw_forms.items()
                if normalize_form(raw).form_key is not None and normalize_form(raw).form_key != raw),
            'distinct_curated_forms':len(curated_counts),
            'curated_form_rows':sum(curated_counts.values()),
            'uncurated_nonmissing_form_rows':sum(count for raw,count in raw_forms.items()
                if normalize_form(raw).form_key is not None and normalize_form(raw).form_normalized is None),
            'aliases':[dict(source_key=k,target=v,rows=key_counts.get(k,0),
                            raw_variants=[dict(value=raw,rows=count) for raw,count in raw_by_key[k].items()])
                       for k,v in FORM_ALIASES.items()],
            'alias_rows':sum(key_counts.get(k,0) for k in FORM_ALIASES),
            'form_key_collisions':[dict(key=k,raw_variants=[dict(value=raw,rows=count) for raw,count in vals.items()])
                                   for k,vals in raw_by_key.items() if k is not None and len(vals)>1],
            'complete_form_profile':[dict(raw_form=raw,rows=count,form_key=normalize_form(raw).form_key,
                                         form_normalized=normalize_form(raw).form_normalized)
                                     for raw,count in raw_forms.most_common()],
            'distinct_raw_presentations':len(raw_presentations),
            'presentation_statuses':dict(statuses),
            'parsed_presentation_percent':statuses['PARSED']/len(drugs)*100 if drugs else 0,
            'presentation_lexical_shapes':[dict(shape=s,rows=n) for s,n in Counter(
                re.sub(NUMBER,'#',ingredient_key(d.presentation)) if d.presentation is not None else None
                for d in drugs).most_common()],
            'complete_raw_presentation_profile':[dict(value=v,rows=n) for v,n in raw_presentations.most_common()],
            'unresolved_presentations':[dict(value=v,rows=n) for v,n in unresolved.most_common()],
            'unresolved_patterns':[dict(shape=v,rows=n) for v,n in unresolved_shapes.most_common()],
            'unresolved_examples':examples,
            'container_types':dict(Counter(str(r[2]) for r in actual_packs if r[2] is not None)),
            'volume_rows':sum(r[6] is not None for r in actual_packs),
            'mass_rows':sum(r[8] is not None for r in actual_packs),
            'form_projection_mismatches':form_mismatches,
            'presentation_projection_mismatches':pack_mismatches,
            'foreign_key_violations':connection.execute('PRAGMA foreign_key_check').fetchall(),
            'integrity_check':connection.execute('PRAGMA integrity_check').fetchall(),
            'projection_sha256':hashlib.sha256(json.dumps([actual_forms,actual_packs],ensure_ascii=False).encode()).hexdigest(),
        }
