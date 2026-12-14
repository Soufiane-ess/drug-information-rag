"""Read-only RMMG link audit and remaining-member diagnostics; never accepts extra links."""

from collections import Counter, defaultdict
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
from typing import Any

from drug_data_sync.ammps.generic_linking import classify, load_sources
from drug_data_sync.ammps.normalization import ingredient_key


PROTECTED = ('ammps_snapshot', 'ammps_drug', 'ammps_withdrawn_drug', 'ammps_generic_group',
             'ammps_generic_drug', 'ammps_active_ingredient_normalized',
             'ammps_drug_form_normalized', 'ammps_drug_presentation_normalized')


def protected_fingerprints(database: Path) -> dict[str, str]:
    with closing(sqlite3.connect(database.resolve().as_uri()+'?mode=ro', uri=True)) as connection:
        connection.execute('BEGIN')
        result = {}
        for table in PROTECTED:
            schema = connection.execute('SELECT sql FROM sqlite_master WHERE name=?', (table,)).fetchone()
            if schema is None:
                continue
            order = ('ammps_drug_id,position' if table == 'ammps_active_ingredient_normalized' else
                     'ammps_drug_id' if table.endswith('_normalized') else 'id')
            rows = connection.execute(f'SELECT * FROM {table} ORDER BY {order}').fetchall()
            result[table] = hashlib.sha256(json.dumps([schema[0], rows], ensure_ascii=False).encode()).hexdigest()
        return result


def fold(value: str | None, upper: bool = True) -> str:
    value = ' '.join((value or '').split())
    return value.upper() if upper else value


def present(value: str | None) -> bool:
    return fold(value) not in ('', '-', 'NA')


def identity(row: dict[str, Any]) -> str:
    return ' '.join(row[field] or '' for field in ('name', 'dosage', 'forme', 'presentation'))


def profile(drugs: list[dict[str, Any]], members: list[dict[str, Any]], upper: bool) -> dict[str, int]:
    """Independent two-sided frequency calculation, not the production classifier."""
    main = Counter((fold(identity(d), upper), d['epi']) for d in drugs
                   if present(d['name']) and present(d['epi']))
    directory = Counter((fold(m['pharmaceutical_specialty'], upper), m['epi']) for m in members
                        if present(m['pharmaceutical_specialty']) and present(m['epi']))
    shared = main.keys() & directory.keys()
    return dict(shared_keys=len(shared), member_rows=sum(directory[k] for k in shared),
                main_rows=sum(main[k] for k in shared),
                pairs=sum(main[k]*directory[k] for k in shared),
                one_to_one_keys=sum(main[k] == directory[k] == 1 for k in shared),
                ambiguous_keys=sum(main[k] != 1 or directory[k] != 1 for k in shared))


def validate(database: Path, snapshot: str) -> dict[str, Any]:
    with closing(sqlite3.connect(database.resolve().as_uri()+'?mode=ro', uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute('PRAGMA query_only=ON')
        connection.execute('BEGIN')
        typed_drugs, typed_members = load_sources(connection, snapshot)
        expected = classify(typed_drugs, typed_members)
        stored = [tuple(row) for row in connection.execute('''SELECT l.* FROM ammps_generic_drug_link l
            JOIN ammps_generic_drug m ON m.id=l.ammps_generic_drug_id
            JOIN ammps_generic_group g ON g.id=m.generic_group_id
            WHERE g.snapshot_id=? ORDER BY l.ammps_generic_drug_id''', (snapshot,))]
        drugs = [dict(r) for r in connection.execute('SELECT * FROM ammps_drug WHERE snapshot_id=? ORDER BY id', (snapshot,))]
        members = [dict(r) for r in connection.execute('''SELECT m.*, g.active_ingredient AS group_active_ingredient,
            g.generic_group,g.administration_route,g.source_page FROM ammps_generic_drug m
            JOIN ammps_generic_group g ON g.id=m.generic_group_id WHERE g.snapshot_id=? ORDER BY m.id''', (snapshot,))]
        ingredients: dict[int, list[dict[str, Any]]] = defaultdict(list)
        for row in connection.execute('''SELECT n.* FROM ammps_active_ingredient_normalized n
            JOIN ammps_drug d ON d.id=n.ammps_drug_id WHERE d.snapshot_id=? ORDER BY n.ammps_drug_id,n.position''', (snapshot,)):
            ingredients[row['ammps_drug_id']].append(dict(row))
        forms = {r['ammps_drug_id']: dict(r) for r in connection.execute('''SELECT n.* FROM ammps_drug_form_normalized n
            JOIN ammps_drug d ON d.id=n.ammps_drug_id WHERE d.snapshot_id=?''', (snapshot,))}
        packs = {r['ammps_drug_id']: dict(r) for r in connection.execute('''SELECT n.* FROM ammps_drug_presentation_normalized n
            JOIN ammps_drug d ON d.id=n.ammps_drug_id WHERE d.snapshot_id=?''', (snapshot,))}
        by_id = {d['id']: d for d in drugs}
        by_identity: dict[str, list[dict[str, Any]]] = defaultdict(list)
        by_group: dict[str, list[dict[str, Any]]] = defaultdict(list)
        by_epi: dict[str, list[int]] = defaultdict(list)
        for d in drugs:
            if present(d['name']): by_identity[fold(identity(d))].append(d)
            if all(present(d[f]) for f in ('active_ingredient', 'dosage', 'forme')):
                by_group[fold(' '.join(d[f] for f in ('active_ingredient', 'dosage', 'forme')))].append(d)
            if present(d['epi']): by_epi[d['epi']].append(d['id'])
        links = {r.ammps_generic_drug_id: r for r in expected}
        named = [m for m in members if present(m['pharmaceutical_specialty'])]
        remaining = [m for m in named if links[m['id']].match_status != 'MATCHED']
        reasons: Counter[str] = Counter()
        signals: Counter[str] = Counter()
        epi_mismatches: Counter[tuple[str | None, str | None]] = Counter()
        audit = []
        for m in remaining:
            specialty = fold(m['pharmaceutical_specialty'])
            identity_candidates = by_identity.get(specialty, [])
            # Full main-list names as literal prefixes: diagnostic only, never accepted links.
            name_candidates = [d for d in drugs if present(d['name']) and specialty.startswith(fold(d['name'])+' ')]
            group_candidates = by_group.get(fold(m['generic_group']), []) if present(m['generic_group']) else []
            group_epi = [d for d in group_candidates if present(m['epi']) and d['epi'] == m['epi']]
            name_epi = [d for d in name_candidates if present(m['epi']) and d['epi'] == m['epi']]
            if not present(m['epi']): reason = 'MISSING_EPI'
            elif identity_candidates: reason = 'IDENTITY_WITH_DIFFERENT_EPI' if all(d['epi'] != m['epi'] for d in identity_candidates) else 'NON_UNIQUE_RELATIONSHIP'
            elif name_candidates: reason = 'NAME_PREFIX_WITH_DIFFERENT_COMMERCIAL_IDENTITY'
            else: reason = 'NO_FULL_NAME_PREFIX_OR_IDENTITY'
            reasons[reason] += 1
            for d in identity_candidates: epi_mismatches[(m['epi'], d['epi'])] += 1
            candidates = {d['id']: d for d in [*identity_candidates, *name_candidates, *group_candidates]}
            signals['identity_without_epi'] += bool(identity_candidates)
            signals['multiple_identity_candidates'] += len(identity_candidates) > 1
            signals['main_name_prefix'] += bool(name_candidates)
            signals['multiple_name_prefix_candidates'] += len(name_candidates) > 1
            signals['name_prefix_exact_epi'] += bool(name_epi)
            signals['group_label_equals_ingredient_dosage_form'] += bool(group_candidates)
            signals['group_label_and_exact_epi'] += bool(group_epi)
            signals['one_group_label_and_exact_epi_candidate'] += len(group_epi) == 1
            signals['exact_epi_in_main'] += present(m['epi']) and m['epi'] in by_epi
            # No RMMG group parsing: compare only whole source labels or literal substrings.
            group_key = ingredient_key(m['generic_group'] or '')
            signals['name_epi_with_stored_form_key_in_specialty'] += any(
                forms.get(d['id'], {}).get('form_key') is not None and
                forms[d['id']]['form_key'] in ingredient_key(m['pharmaceutical_specialty']) for d in name_epi)
            signals['name_epi_with_literal_dosage_in_specialty'] += any(
                present(d['dosage']) and fold(d['dosage']) in specialty for d in name_epi)
            signals['name_epi_with_literal_presentation_in_specialty'] += any(
                present(d['presentation']) and fold(d['presentation']) in specialty for d in name_epi)
            signals['name_epi_with_parsed_strength'] += any(
                any(n['strength_status'] == 'PARSED' for n in ingredients[d['id']]) for d in name_epi)
            signals['name_epi_with_parsed_presentation'] += any(
                packs.get(d['id'], {}).get('presentation_status') == 'PARSED' for d in name_epi)
            signals['name_epi_with_all_ingredient_keys_in_group_label'] += any(
                ingredients[d['id']] and all(n['ingredient_key'] in group_key for n in ingredients[d['id']]) for d in name_epi)
            audit.append(dict(member=m, status=links[m['id']].match_status, reason=reason,
                              identity_candidate_ids=[d['id'] for d in identity_candidates],
                              name_prefix_candidate_ids=[d['id'] for d in name_candidates],
                              group_label_candidate_ids=[d['id'] for d in group_candidates],
                              candidates=[dict(source=d, normalized_ingredients=ingredients[d['id']],
                                               normalized_form=forms.get(d['id']), normalized_presentation=packs.get(d['id']))
                                          for _, d in sorted(candidates.items())]))
        pairs = Counter((m['type'], by_id[links[m['id']].ammps_drug_id]['pp_gn'])
                        for m in members if links[m['id']].match_status == 'MATCHED')
        extra_case = []
        for m in members:
            link = links[m['id']]
            if link.match_status == 'MATCHED':
                d = by_id[link.ammps_drug_id]
                if fold(m['pharmaceutical_specialty'], False) != fold(identity(d), False):
                    extra_case.append(dict(member_id=m['id'], drug_id=d['id'], specialty=m['pharmaceutical_specialty'],
                                           main_identity=identity(d), epi=m['epi']))
        barcodes = Counter(m['ean13'] for m in members if present(m['ean13']))
        stored_map = {row[0]: row for row in stored}
        mismatches = [dict(member_id=row[0], stored_link=stored_map.get(row[0]), expected_link=tuple(row))
                      for row in expected if stored_map.get(row[0]) != tuple(row)]
        cross_snapshot = connection.execute('''SELECT l.* FROM ammps_generic_drug_link l
            JOIN ammps_generic_drug m ON m.id=l.ammps_generic_drug_id
            JOIN ammps_generic_group g ON g.id=m.generic_group_id
            JOIN ammps_drug d ON d.id=l.ammps_drug_id
            WHERE g.snapshot_id != d.snapshot_id AND (g.snapshot_id=? OR d.snapshot_id=?)''', (snapshot, snapshot)).fetchall()
        statuses = ('MATCHED', 'NOT_MATCHED', 'AMBIGUOUS', 'PLACEHOLDER')
        expected_counts = Counter(r.match_status for r in expected)
        stored_counts = Counter(r[3] for r in stored)
        independent = profile(drugs, members, True)
        uniqueness_proven = (stored_counts['MATCHED'] == independent['one_to_one_keys']
                             == len({r[1] for r in stored if r[1] is not None}) and not mismatches)
        return dict(snapshot_id=snapshot, total_members=len(members), named_members=len(named),
                    placeholder_members=len(members)-len(named), main_drugs=len(drugs),
                    whitespace_only_overlap=profile(drugs, members, False),
                    whitespace_uppercase_overlap=independent,
                    accepted_uniqueness_proven=uniqueness_proven,
                    named_member_coverage_percent=expected_counts['MATCHED']/len(named)*100 if named else 0,
                    expected_statuses={s: expected_counts[s] for s in statuses},
                    stored_statuses={s: stored_counts[s] for s in statuses},
                    projection_mismatches=len(mismatches), mismatch_examples=mismatches,
                    stored_links=len(stored), matched_distinct_main_ids=len({r[1] for r in stored if r[1] is not None}),
                    cross_snapshot_links=[tuple(r) for r in cross_snapshot],
                    case_only_additions=extra_case,
                    type_pp_gn=[dict(type=a, pp_gn=b, count=n) for (a,b), n in pairs.most_common()],
                    remaining_named_members=len(remaining), remaining_reasons=dict(reasons),
                    overlapping_diagnostic_signals=dict(signals),
                    identity_epi_disagreements=[dict(rmmg_epi=a, main_epi=b, pairs=n) for (a,b), n in epi_mismatches.most_common()],
                    absent_epi_labels=[dict(epi=v, members=n) for v,n in Counter(m['epi'] for m in remaining
                        if present(m['epi']) and m['epi'] not in by_epi).most_common()],
                    missing_fields_remaining={f: sum(not present(m[f]) for m in remaining)
                        for f in ('pharmaceutical_specialty','epi','ean13','type','generic_group','administration_route','group_active_ingredient')},
                    remaining_route_counts=dict(Counter(m['administration_route'] for m in remaining)),
                    remaining_type_counts=dict(Counter(m['type'] for m in remaining)),
                    ean=dict(usable_rows=sum(barcodes.values()), distinct=len(barcodes),
                             missing_or_placeholder=len(members)-sum(barcodes.values()),
                             lengths=dict(Counter(len(m['ean13']) for m in members if present(m['ean13']))),
                             repeated=[dict(value=v,count=n) for v,n in barcodes.items() if n>1],
                             non_13_digit_values=[dict(value=v,count=n) for v,n in barcodes.items()
                                                  if len(v)!=13 or not v.isascii() or not v.isdigit()],
                             remaining_usable_rows=sum(present(m['ean13']) for m in remaining),
                             main_columns=[r['name'] for r in connection.execute('PRAGMA table_info(ammps_drug)')]),
                    remaining_audit=audit,
                    foreign_key_violations=[tuple(r) for r in connection.execute('PRAGMA foreign_key_check')],
                    integrity_check=[tuple(r) for r in connection.execute('PRAGMA integrity_check')],
                    link_sha256=hashlib.sha256(json.dumps(stored, ensure_ascii=False).encode()).hexdigest())
