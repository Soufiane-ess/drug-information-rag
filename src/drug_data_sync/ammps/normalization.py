"""Conservative ingredient/strength projection of structured AMMPS source rows."""

from contextlib import closing
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
import re
import sqlite3
from typing import Literal, NamedTuple
import unicodedata


Status = Literal['PARSED', 'MISSING', 'UNRESOLVED']
PLACEHOLDERS = {'', '-', 'NA'}
# Explicit observed spellings; no unit conversion, case folding or activity aliases.
UNITS = {
    'MG', 'G', 'g', 'µG', 'µg', 'μG', 'μg', 'Μg', 'MCG', 'UG',
    'ML', 'L', 'UI', 'U', 'MBQ', 'GBQ', 'MUI', 'KUI', 'MU', 'MMOL',
    'IR', 'UBT', 'U.CEIP', 'UNITES', 'DOSE', '%',
    'UI ANTI XA', 'UI AXA', 'UI ANTI - XA', 'MG I', 'MG IODE',
}
BASIS_UNITS = {'ML', 'L', 'G', 'DOSE', 'H', 'HEURES'}
VOLUME_UNITS = {'ML', 'L'}
NUMBER = r'(?:[0-9]+(?:[.,][0-9]+)?|[.,][0-9]+)'
QUANTITY = re.compile(rf'(?P<value>{NUMBER})\s*(?P<unit>.+)')
BASIS = re.compile(rf'(?:(?P<value>{NUMBER})\s*)?(?P<unit>.+)')
PUNCTUATION = str.maketrans({'’': "'", '‘': "'", 'ʼ': "'", '‐': '-', '‑': '-'})


class Strength(NamedTuple):
    strength_value: str | None = None
    strength_unit: str | None = None
    strength_basis_value: str | None = None
    strength_basis_unit: str | None = None
    strength_status: Status = 'UNRESOLVED'


@dataclass(frozen=True)
class Ingredient:
    position: int
    ingredient_raw: str
    ingredient_key: str
    strength: Strength


class NormalizationSummary(NamedTuple):
    drugs: int
    ingredient_rows: int
    parsed: int
    missing: int
    unresolved: int


def ingredient_key(value: str) -> str:
    value = unicodedata.normalize('NFD', value.translate(PUNCTUATION).upper())
    return ' '.join(''.join(c for c in value if not unicodedata.combining(c)).split())


def decimal_text(value: str) -> str:
    # Fixed-point formatting avoids Decimal context precision/rounding effects.
    result = format(Decimal(value.replace(',', '.')), 'f')
    return result.rstrip('0').rstrip('.') if '.' in result else result


def quantity(value: str) -> tuple[str, str] | None:
    match = QUANTITY.fullmatch(' '.join(value.split()))
    if match is None:
        return None
    unit = ' '.join(match['unit'].split())
    if unit not in UNITS:
        return None
    return decimal_text(match['value']), unit


def parse_strengths(dosage: str | None, ingredient_count: int) -> list[Strength]:
    """All-or-none positional mapping; unsupported syntax never leaks partial values."""
    if ingredient_count < 1:
        return []
    if dosage is None or dosage.strip().upper() in PLACEHOLDERS:
        return [Strength(strength_status='MISSING')] * ingredient_count
    unresolved = [Strength()] * ingredient_count
    if '+' in dosage:
        return unresolved
    parts = dosage.split('/')
    if ingredient_count == 1:
        numerator = quantity(parts[0])
        if numerator is None:
            return unresolved
        if len(parts) == 1:
            return [Strength(*numerator, strength_status='PARSED')]
        if len(parts) != 2:
            return unresolved
        basis = BASIS.fullmatch(' '.join(parts[1].split()))
        if basis is None or basis['unit'].strip() not in BASIS_UNITS:
            return unresolved
        basis_value = decimal_text(basis['value'] or '1')
        if Decimal(basis_value) <= 0:
            return unresolved
        return [Strength(*numerator, basis_value, basis['unit'].strip(), 'PARSED')]
    if len(parts) != ingredient_count:
        return unresolved
    amounts = [quantity(part) for part in parts]
    if any(amount is None for amount in amounts):
        return unresolved
    # A trailing volume could be a shared basis, not an ingredient quantity.
    # A mixed-unit sequence ending in G could likewise describe a mass basis.
    complete = [amount for amount in amounts if amount is not None]
    if (any(unit in VOLUME_UNITS for _, unit in complete)
            or (complete[-1][1] == 'G' and any(unit != 'G' for _, unit in complete[:-1]))):
        return unresolved
    return [Strength(*amount, strength_status='PARSED') for amount in complete]


def normalize_ingredients(active_ingredient: str | None, dosage: str | None) -> list[Ingredient]:
    if active_ingredient is None:
        return []
    parts = active_ingredient.split('//')
    keys = [ingredient_key(part) for part in parts]
    strengths = parse_strengths(dosage, len(parts))
    # Do not align a shortened list after dropping a missing ingredient slot.
    if any(key in PLACEHOLDERS for key in keys) and any(s.strength_status != 'MISSING' for s in strengths):
        strengths = [Strength()] * len(parts)
    return [Ingredient(position, raw, key, strength)
            for position, (raw, key, strength) in enumerate(zip(parts, keys, strengths), 1)
            if key not in PLACEHOLDERS]


def normalize_snapshot(database_path: Path, snapshot_id: str) -> NormalizationSummary:
    # rw deliberately requires an existing database; normalization never creates source data.
    with closing(sqlite3.connect(database_path.resolve().as_uri() + '?mode=rw', uri=True)) as connection:
        connection.execute('PRAGMA foreign_keys = ON')
        with connection:
            connection.execute('BEGIN')
            if connection.execute('SELECT 1 FROM ammps_snapshot WHERE id=?', (snapshot_id,)).fetchone() is None:
                raise ValueError(f'Snapshot not found: {snapshot_id}')
            connection.execute('''CREATE TABLE IF NOT EXISTS ammps_active_ingredient_normalized (
                ammps_drug_id INTEGER NOT NULL REFERENCES ammps_drug(id) ON DELETE CASCADE,
                position INTEGER NOT NULL CHECK(position > 0),
                ingredient_raw TEXT NOT NULL,
                ingredient_key TEXT NOT NULL,
                strength_value TEXT,
                strength_unit TEXT,
                strength_basis_value TEXT,
                strength_basis_unit TEXT,
                strength_status TEXT NOT NULL CHECK(strength_status IN ('PARSED','MISSING','UNRESOLVED')),
                PRIMARY KEY(ammps_drug_id, position),
                CHECK((strength_basis_value IS NULL) = (strength_basis_unit IS NULL)),
                CHECK((strength_status = 'PARSED' AND strength_value IS NOT NULL AND strength_unit IS NOT NULL)
                    OR (strength_status != 'PARSED' AND strength_value IS NULL AND strength_unit IS NULL
                        AND strength_basis_value IS NULL AND strength_basis_unit IS NULL))
            )''')
            connection.execute('''DELETE FROM ammps_active_ingredient_normalized WHERE ammps_drug_id IN
                (SELECT id FROM ammps_drug WHERE snapshot_id=?)''', (snapshot_id,))
            drugs: list[tuple[int, str | None, str | None]] = connection.execute(
                'SELECT id, active_ingredient, dosage FROM ammps_drug WHERE snapshot_id=? ORDER BY id',
                (snapshot_id,)).fetchall()
            counts: dict[Status, int] = {'PARSED': 0, 'MISSING': 0, 'UNRESOLVED': 0}
            for drug_id, active, dosage in drugs:
                for row in normalize_ingredients(active, dosage):
                    connection.execute('''INSERT INTO ammps_active_ingredient_normalized VALUES
                        (?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                        (drug_id, row.position, row.ingredient_raw, row.ingredient_key, *row.strength))
                    counts[row.strength.strength_status] += 1
            if connection.execute('PRAGMA foreign_key_check').fetchall():
                raise ValueError('Foreign-key integrity failure')
        return NormalizationSummary(len(drugs), sum(counts.values()), counts['PARSED'],
                                    counts['MISSING'], counts['UNRESOLVED'])
