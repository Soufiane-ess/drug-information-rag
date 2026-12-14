"""Conservative RMMG label projections, independent of medicine links and route."""

from collections import Counter
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
import re
import sqlite3
from typing import NamedTuple

from drug_data_sync.ammps.form_presentation import Form, normalize_form
from drug_data_sync.ammps.normalization import (
    Ingredient, NUMBER, PLACEHOLDERS, Status, UNITS, ingredient_key, normalize_ingredients,
)


# Complete source suffixes reviewed in the 674-label profile. Recognition does
# not alias spelling, release characteristics, route words, devices or packaging.
# Numeric device-volume suffixes and dialysis mixtures are intentionally absent.
FORM_SUFFIXES = frozenset('''COMPRIME
COMPRIME PELLICULE
COMPRIME ENROBE
COMPRIME SECABLE
COMPRIME EFFERVESCENT
COMPRIME ORODISPERSIBLE
COMPRIME DISPERSIBLE
COMPRIME GASTRO-RESISTANT
COMPRIME PELLICULE SECABLE
COMPRIME PELLICULE A LIBERATION PROLONGEE
COMPRIME A LIBERATION PROLONGEE
COMPRIME PELICULLE
COMPRIME A CROQUER
COMPRIME DRAGEFIE
COMPRIME PELLICULE SECABLE A LIBERATION PROLONGEE
COMPRIME PELICULLE GASTRO-RESISTANT
COMPRIME ENROBE SECABLE
COMPRIME ENROBE GASTRO-RESISTANT
COMPRIME EFFERVESCENT SECABLE
COMPRIMES GASTRO-RESISTANTS
GELULE
GELULE A LIBERATION PROLONGEE
GELULE GASTRO-RESISTANTE
GELULE POUR INHALATION
MICROGRANULES GASTRORESISTANTS EN GELULE
MICROGRANULES GASTRO-RESISTANTS EN GELULE
MICROGRANULE GASTRO-RESISTANT EN GELULE
MICROGRANULES EN GELULE
CAPSULE
CAPSULE MOLLE
CAPSULES MOLLES
CAPSULE MOLLE ORALE OU VAGINALE
SACHET
SUPPOSITOIRE
SOLUTION
SOLUTION INJECTABLE
SOLUTION BUVABLE
SOLUTION A DILUER POUR PERFUSION
SOLUTION POUR PERFUSION
SOLUTION POUR INJECTION IM/IV
SOLUTION BUVABLE EN FLACON
SOLUTION BUVABLE SANS SUCRE ADULTE
SOLUTION INJECTABLE (IV)
SOLUTION POUR INJECTION OU PERFUTION IV
SOLUTION INJECTABLE POUR PERFUSION
SOLUTION INJECTABLE EN CARTOUCHE
SOLUTION INJECTABLE EN FLACON
SOLUTION INJECTABLE EN SERINGUE PRE-REMPLIE
SOLUTION INJECTABLE (IM,IV, RECTALE)
SOLUTION MOUSSANTE POUR APPLICATION CUTANEE
SOLUTION DERMIQUE
SOLUTION GYNECOLOGIQUE
SUSPENSION BUVABLE
SUSPENSION INJECTABLE
SUSPENSION POUR INHALATION
SUSPENSION INJECTABLE EN CARTOUCHE
SUSPENSION POUR PULVERISATION NASALE
SOLUTE INJECTABLE
SOLUTE INJECTABLE IM
CREME
CREME DERMIQUE
SIROP
SIROP ADULTE
COLLYRE
COLLYRE EN SOLUTION
GEL
GEL DERMIQUE
POMMADE
OVULE GYNECOLOGIQUE
POCHE
AEROSOL
LIQUIDE POUR INHALATION
EMULSION INJECTABLE ET POUR PERFUSION
POUDRE POUR SUSPENSION BUVABLE
POUDRE POUR PREPARATION INJECTABLE
POUDRE POUR SOLUTION BUVABLE
POUDRE POUR SOLUTION ORALE
POUDRE POUR SOLUTION INJECTABLE
POUDRE POUR SOLUTION A DILUER POUR PERFUSION
POUDRE POUR SUSPENSION ORALE
POUDRE POUR SUSPENSION BUVABLE EN FLACON
POUDRE POUR SUPENSION BUVABLE EN SACHET-DOSE
POUDRE ORALE EN SACHETS
POUDRE POUR SOLUTION POUR PERFUSION
POUDRE POUR SOLUTION INJECTABLE OU POUR PERFUSION
POUDRE POUR PERFUSION
GRANULE POUR SUSPENSION BUVABLE
GRANULE POUR SUSPENSION BUVABLE EN SACHET
LYOPHILISAT POUR PERFUSION IV'''.splitlines())
NUMERIC_START = re.compile(rf'(?<!\S){NUMBER}(?=\s|%|$)')
# Additional observed labels delimit dosage text only; the unchanged strength
# parser still rejects these units/bases. Unknown words never leak into a dose.
UNIT_TOKEN = '(?:' + '|'.join(re.escape(u) for u in sorted(
    UNITS | {'UCEIP', 'CUIL SOUPE'}, key=lambda u: (-len(u), u))) + ')'
QUANTITY_TOKEN = rf'{NUMBER}\s*{UNIT_TOKEN}'
DOSAGE_TEXT = re.compile(rf'{QUANTITY_TOKEN}(?:\s*[/+\-]\s*(?:{QUANTITY_TOKEN}|{UNIT_TOKEN}))*')


@dataclass(frozen=True)
class GroupIdentity:
    dosage_raw: str | None = None
    form_raw: str | None = None
    form: Form = Form()
    identity_status: Status = 'UNRESOLVED'
    parse_reason: str = 'UNSUPPORTED_STRUCTURE'
    ingredients: tuple[Ingredient, ...] = ()


class GroupSummary(NamedTuple):
    groups: int
    ingredient_rows: int
    parsed: int
    missing: int
    unresolved: int


def balanced(value: str) -> bool:
    depth = 0
    for char in value:
        if char == '(': depth += 1
        if char == ')': depth -= 1
        if depth < 0: return False
    return depth == 0


def parse_generic_group(value: str | None) -> GroupIdentity:
    if value is None or ingredient_key(value) in PLACEHOLDERS:
        return GroupIdentity(identity_status='MISSING', parse_reason='MISSING_LABEL')
    text = value.strip()
    # Choose the longest complete reviewed suffix; never strip unknown tail text.
    suffixes = [m.end() for m in re.finditer(r'\s+', text)
                if ingredient_key(text[m.end():]) in FORM_SUFFIXES]
    if not suffixes:
        return GroupIdentity(parse_reason='UNSUPPORTED_FORM_OR_BOUNDARY')
    form_start = min(suffixes)
    prefix = text[:form_start].rstrip()
    form_raw = text[form_start:]
    boundaries = [m.start() for m in NUMERIC_START.finditer(prefix) if balanced(prefix[:m.start()])]
    if not boundaries:
        return GroupIdentity()
    start = boundaries[0]
    active = prefix[:start].rstrip()
    dosage = prefix[start:]
    # Unitless scalars have a clear boundary but no inferred unit. Other unclear
    # starts (e.g. insulin BIPHASIQUE 30 / 70 100 UI) expose no partial identity.
    if not (re.fullmatch(NUMBER, dosage) or DOSAGE_TEXT.fullmatch(' '.join(dosage.split()))):
        return GroupIdentity(parse_reason='AMBIGUOUS_STRENGTH_BOUNDARY')
    parts = active.split('//')
    if (not active or not balanced(active) or any(ingredient_key(p) in PLACEHOLDERS for p in parts)
            or any('/' in p or '+' in p for p in parts)):
        return GroupIdentity(parse_reason='AMBIGUOUS_INGREDIENTS')
    ingredients = tuple(normalize_ingredients(active, dosage))
    parsed = all(i.strength.strength_status == 'PARSED' for i in ingredients)
    return GroupIdentity(dosage, form_raw, normalize_form(form_raw),
                         'PARSED' if parsed else 'UNRESOLVED',
                         'EXPLICIT_IDENTITY' if parsed else 'UNRESOLVED_STRENGTH', ingredients)


def normalize_generic_groups(database: Path, snapshot: str) -> GroupSummary:
    with closing(sqlite3.connect(database.resolve().as_uri()+'?mode=rw', uri=True)) as connection:
        connection.execute('PRAGMA foreign_keys=ON')
        with connection:
            connection.execute('BEGIN')
            if connection.execute('SELECT 1 FROM ammps_snapshot WHERE id=?', (snapshot,)).fetchone() is None:
                raise ValueError(f'Snapshot not found: {snapshot}')
            connection.execute('''CREATE TABLE IF NOT EXISTS ammps_generic_group_normalized (
                ammps_generic_group_id INTEGER PRIMARY KEY REFERENCES ammps_generic_group(id) ON DELETE CASCADE,
                dosage_raw TEXT, form_raw TEXT, form_key TEXT, form_normalized TEXT,
                identity_status TEXT NOT NULL CHECK(identity_status IN ('PARSED','MISSING','UNRESOLVED')),
                parse_reason TEXT NOT NULL,
                CHECK((form_raw IS NULL)=(form_key IS NULL)),
                CHECK(form_normalized IS NULL OR form_key IS NOT NULL),
                CHECK(identity_status!='PARSED' OR (dosage_raw IS NOT NULL AND form_key IS NOT NULL)),
                CHECK(identity_status!='MISSING' OR (dosage_raw IS NULL AND form_raw IS NULL AND form_key IS NULL AND form_normalized IS NULL))
            )''')
            connection.execute('''CREATE TABLE IF NOT EXISTS ammps_generic_group_ingredient_normalized (
                ammps_generic_group_id INTEGER NOT NULL REFERENCES ammps_generic_group_normalized(ammps_generic_group_id) ON DELETE CASCADE,
                position INTEGER NOT NULL CHECK(position>0), ingredient_raw TEXT NOT NULL, ingredient_key TEXT NOT NULL,
                strength_value TEXT, strength_unit TEXT, strength_basis_value TEXT, strength_basis_unit TEXT,
                strength_status TEXT NOT NULL CHECK(strength_status IN ('PARSED','MISSING','UNRESOLVED')),
                PRIMARY KEY(ammps_generic_group_id,position),
                CHECK((strength_basis_value IS NULL)=(strength_basis_unit IS NULL)),
                CHECK((strength_status='PARSED' AND strength_value IS NOT NULL AND strength_unit IS NOT NULL)
                    OR (strength_status!='PARSED' AND strength_value IS NULL AND strength_unit IS NULL
                        AND strength_basis_value IS NULL AND strength_basis_unit IS NULL))
            )''')
            connection.execute('''DELETE FROM ammps_generic_group_normalized WHERE ammps_generic_group_id IN
                (SELECT id FROM ammps_generic_group WHERE snapshot_id=?)''', (snapshot,))
            rows: list[tuple[int, str | None]] = connection.execute(
                'SELECT id,generic_group FROM ammps_generic_group WHERE snapshot_id=? ORDER BY id', (snapshot,)).fetchall()
            counts: Counter[Status] = Counter()
            ingredient_count = 0
            for group_id, label in rows:
                result = parse_generic_group(label)
                connection.execute('INSERT INTO ammps_generic_group_normalized VALUES (?,?,?,?,?,?,?)',
                                   (group_id,result.dosage_raw,result.form_raw,*result.form,result.identity_status,result.parse_reason))
                for i in result.ingredients:
                    connection.execute('INSERT INTO ammps_generic_group_ingredient_normalized VALUES (?,?,?,?,?,?,?,?,?)',
                                       (group_id,i.position,i.ingredient_raw,i.ingredient_key,*i.strength))
                counts[result.identity_status] += 1
                ingredient_count += len(result.ingredients)
            if connection.execute('PRAGMA foreign_key_check').fetchall():
                raise ValueError('Foreign-key integrity failure')
        return GroupSummary(len(rows),ingredient_count,counts['PARSED'],counts['MISSING'],counts['UNRESOLVED'])
