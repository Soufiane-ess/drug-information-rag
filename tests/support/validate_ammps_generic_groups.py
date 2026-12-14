"""Read-only RMMG label profile, projection audit and validation against existing links."""

from collections import Counter, defaultdict
from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import sqlite3
from typing import Any, Literal

from drug_data_sync.ammps.generic_normalization import parse_generic_group
from drug_data_sync.ammps.normalization import NUMBER, ingredient_key
from tests.support.validate_ammps_generic_links import protected_fingerprints as normalization_fingerprints


Agreement = Literal['AGREES', 'DISAGREES', 'NOT_COMPARABLE']


def protected_fingerprints(database: Path) -> dict[str, str]:
    result = normalization_fingerprints(database)
    with closing(sqlite3.connect(database.resolve().as_uri()+'?mode=ro', uri=True)) as connection:
        schema = connection.execute("SELECT sql FROM sqlite_master WHERE name='ammps_generic_drug_link'").fetchone()
        if schema is not None:
            rows = connection.execute('SELECT * FROM ammps_generic_drug_link ORDER BY ammps_generic_drug_id').fetchall()
            result['ammps_generic_drug_link'] = hashlib.sha256(json.dumps([schema[0],rows],ensure_ascii=False).encode()).hexdigest()
    return result


def compare_identity(group: dict[str, Any] | None, group_ingredients: list[dict[str, Any]],
                     main_form: dict[str, Any] | None, main_ingredients: list[dict[str, Any]]) -> dict[str, Agreement]:
    result: dict[str, Agreement] = dict(ingredients='NOT_COMPARABLE', strengths='NOT_COMPARABLE',
                                      forms='NOT_COMPARABLE', complete='NOT_COMPARABLE')
    if group_ingredients and main_ingredients:
        # Order and qualifiers are significant; no aliases, sorting or deduplication.
        result['ingredients'] = ('AGREES' if [(r['position'],r['ingredient_key']) for r in group_ingredients]
                                 == [(r['position'],r['ingredient_key']) for r in main_ingredients] else 'DISAGREES')
        if all(r['strength_status']=='PARSED' for r in [*group_ingredients,*main_ingredients]):
            fields = ('position','strength_value','strength_unit','strength_basis_value','strength_basis_unit')
            result['strengths'] = ('AGREES' if [tuple(r[f] for f in fields) for r in group_ingredients]
                                   == [tuple(r[f] for f in fields) for r in main_ingredients] else 'DISAGREES')
    if group is not None and main_form is not None and group['form_key'] and main_form['form_key']:
        result['forms'] = ('AGREES' if (group['form_normalized'] or group['form_key'])
                           == (main_form['form_normalized'] or main_form['form_key']) else 'DISAGREES')
    if all(result[k] != 'NOT_COMPARABLE' for k in ('ingredients','strengths','forms')):
        result['complete'] = 'AGREES' if all(result[k]=='AGREES' for k in ('ingredients','strengths','forms')) else 'DISAGREES'
    return result


def validate(database: Path, snapshot: str) -> dict[str, Any]:
    with closing(sqlite3.connect(database.resolve().as_uri()+'?mode=ro', uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute('PRAGMA query_only=ON')
        connection.execute('BEGIN')
        if connection.execute('SELECT 1 FROM ammps_snapshot WHERE id=?',(snapshot,)).fetchone() is None:
            raise ValueError(f'Snapshot not found: {snapshot}')
        sources = [dict(r) for r in connection.execute('''SELECT g.*,COUNT(m.id) AS members FROM ammps_generic_group g
            LEFT JOIN ammps_generic_drug m ON m.generic_group_id=g.id WHERE g.snapshot_id=? GROUP BY g.id ORDER BY g.id''',(snapshot,))]
        stored_groups = [dict(r) for r in connection.execute('''SELECT n.* FROM ammps_generic_group_normalized n
            JOIN ammps_generic_group g ON g.id=n.ammps_generic_group_id WHERE g.snapshot_id=? ORDER BY n.ammps_generic_group_id''',(snapshot,))]
        stored_ingredients = [dict(r) for r in connection.execute('''SELECT n.* FROM ammps_generic_group_ingredient_normalized n
            JOIN ammps_generic_group g ON g.id=n.ammps_generic_group_id WHERE g.snapshot_id=?
            ORDER BY n.ammps_generic_group_id,n.position''',(snapshot,))]
        expected_groups = []
        expected_ingredients = []
        for g in sources:
            parsed = parse_generic_group(g['generic_group'])
            expected_groups.append((g['id'],parsed.dosage_raw,parsed.form_raw,*parsed.form,parsed.identity_status,parsed.parse_reason))
            for i in parsed.ingredients:
                expected_ingredients.append((g['id'],i.position,i.ingredient_raw,i.ingredient_key,*i.strength))
        expected = {r[0]:r for r in expected_groups}
        actual = {r['ammps_generic_group_id']:tuple(r.values()) for r in stored_groups}
        group_mismatches = sum(expected.get(k)!=actual.get(k) for k in expected.keys()|actual.keys())
        expected_child = {(r[0],r[1]):r for r in expected_ingredients}
        actual_child = {(r['ammps_generic_group_id'],r['position']):tuple(r.values()) for r in stored_ingredients}
        ingredient_mismatches = sum(expected_child.get(k)!=actual_child.get(k) for k in expected_child.keys()|actual_child.keys())
        group_map = {g['ammps_generic_group_id']:g for g in stored_groups}
        child_map: dict[int,list[dict[str, Any]]] = defaultdict(list)
        for i in stored_ingredients: child_map[i['ammps_generic_group_id']].append(i)
        main_children: dict[int,list[dict[str, Any]]] = defaultdict(list)
        for row in connection.execute('''SELECT n.* FROM ammps_active_ingredient_normalized n
            JOIN ammps_drug d ON d.id=n.ammps_drug_id WHERE d.snapshot_id=? ORDER BY n.ammps_drug_id,n.position''',(snapshot,)):
            main_children[row['ammps_drug_id']].append(dict(row))
        main_forms = {r['ammps_drug_id']:dict(r) for r in connection.execute('''SELECT n.* FROM ammps_drug_form_normalized n
            JOIN ammps_drug d ON d.id=n.ammps_drug_id WHERE d.snapshot_id=?''',(snapshot,))}
        links = [dict(r) for r in connection.execute('''SELECT l.ammps_generic_drug_id,l.ammps_drug_id,m.generic_group_id,
            m.pharmaceutical_specialty,d.active_ingredient,d.dosage,d.forme,d.snapshot_id AS main_snapshot
            FROM ammps_generic_drug_link l JOIN ammps_generic_drug m ON m.id=l.ammps_generic_drug_id
            JOIN ammps_generic_group g ON g.id=m.generic_group_id JOIN ammps_drug d ON d.id=l.ammps_drug_id
            WHERE g.snapshot_id=? AND l.match_status='MATCHED' ORDER BY l.ammps_generic_drug_id''',(snapshot,))]
        counts: dict[str,Counter[str]] = {f:Counter() for f in ('ingredients','strengths','forms','complete')}
        source_map = {g['id']:g for g in sources}
        comparisons = []
        trusted_group_counts: Counter[int] = Counter()
        for link in links:
            gid, did = link['generic_group_id'],link['ammps_drug_id']
            agreements = compare_identity(group_map.get(gid),child_map[gid],main_forms.get(did),main_children[did])
            for field,status in agreements.items(): counts[field][status] += 1
            trusted_group_counts[gid] += 1
            comparisons.append(dict(**link,group_label=source_map[gid]['generic_group'],
                                    group_identity=group_map.get(gid),group_ingredients=child_map[gid],
                                    main_form=main_forms.get(did),main_ingredients=main_children[did],comparison=agreements))
        profile = []
        unresolved_patterns: Counter[str] = Counter()
        for g in sources:
            stored = group_map.get(g['id'])
            entry = dict(group_id=g['id'],raw_label=g['generic_group'],members=g['members'],
                         trusted_links=trusted_group_counts[g['id']],stored_identity=stored,
                         ingredients=child_map[g['id']])
            profile.append(entry)
            if stored and stored['identity_status']=='UNRESOLVED':
                shape = re.sub(NUMBER,'#',ingredient_key(g['generic_group'] or ''))
                unresolved_patterns[shape] += 1
        statuses = ('PARSED','MISSING','UNRESOLVED')
        agreements = ('AGREES','DISAGREES','NOT_COMPARABLE')
        return dict(snapshot_id=snapshot,groups=len(sources),distinct_raw_labels=len({g['generic_group'] for g in sources}),
                    group_rows=len(stored_groups),ingredient_rows=len(stored_ingredients),
                    identity_statuses={s:sum(g['identity_status']==s for g in stored_groups) for s in statuses},
                    ingredient_strength_statuses={s:sum(i['strength_status']==s for i in stored_ingredients) for s in statuses},
                    parse_reasons=dict(Counter(g['parse_reason'] for g in stored_groups)),
                    form_suffix_frequencies=dict(Counter(g['form_key'] for g in stored_groups if g['form_key'])),
                    ingredient_counts=dict(Counter(len(child_map[g['id']]) for g in sources)),
                    parsed_coverage_percent=sum(g['identity_status']=='PARSED' for g in stored_groups)/len(sources)*100 if sources else 0,
                    unresolved_patterns=[dict(pattern=p,groups=n) for p,n in unresolved_patterns.most_common()],
                    complete_group_profile=profile,
                    trusted_links=len(links),distinct_trusted_groups=len(trusted_group_counts),
                    comparison_counts={f:{s:counts[f][s] for s in agreements} for f in counts},
                    comparisons=comparisons,
                    group_projection_mismatches=group_mismatches,ingredient_projection_mismatches=ingredient_mismatches,
                    cross_snapshot_links=sum(l['main_snapshot']!=snapshot for l in links),
                    foreign_key_violations=[tuple(r) for r in connection.execute('PRAGMA foreign_key_check')],
                    integrity_check=[tuple(r) for r in connection.execute('PRAGMA integrity_check')],
                    projection_sha256=hashlib.sha256(json.dumps([list(actual.values()),list(actual_child.values())],ensure_ascii=False).encode()).hexdigest())
