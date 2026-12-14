"""Reviewed form equivalents and all-or-none AMMPS presentation structures."""

from contextlib import closing
from decimal import Decimal
from pathlib import Path
import re
import sqlite3
from typing import NamedTuple

from drug_data_sync.ammps.normalization import NUMBER, PLACEHOLDERS, Status, decimal_text, ingredient_key


# Whole comparison keys only: singular/plural changes preserve all modifiers.
FORM_ALIASES = {
    'COMPRIMES': 'COMPRIME',
    'GELULES': 'GELULE',
    'COMPRIMES PELLICULES': 'COMPRIME PELLICULE',
    'COMPRIMES ENROBES': 'COMPRIME ENROBE',
    'COMPRIMES SECABLES': 'COMPRIME SECABLE',
    'COMPRIMES PELLICULES SECABLES': 'COMPRIME PELLICULE SECABLE',
    'COMPRIMES PELLICULES A LIBERATION PROLONGEE': 'COMPRIME PELLICULE A LIBERATION PROLONGEE',
    'CAPSULES MOLLES': 'CAPSULE MOLLE',
}
CURATED_FORMS = frozenset(FORM_ALIASES.values())

# Container labels are kept as written in the comparison text, not aliased.
# Separate accessories/materials absent from these complete phrases are rejected.
SINGULAR_CONTAINERS = {
    'FLACON', 'TUBE', 'BIDON', 'POCHE', 'AMPOULE', 'CARTOUCHE', 'SERINGUE',
    'STYLO', 'SACHET', 'AEROSOL', 'RECIPIENT',
    'SERINGUE PRE-REMPLIE', 'SERINGUE PREREMPLIE', 'STYLO PRE-REMPLI',
    'FLACON MONODOSE', 'FLACON COMPTE-GOUTTES', 'FLACON COMPTE - GOUTTES',
    'AMPOULE INJECTABLE', 'SACHET-DOSE', 'SACHET DOSE',
}
CONTAINERS = SINGULAR_CONTAINERS | {
    'FLACONS', 'TUBES', 'BIDONS', 'POCHES', 'AMPOULES', 'CARTOUCHES',
    'SERINGUES', 'STYLOS', 'SACHETS', 'RECIPIENTS', 'RECIPIENTS UNIDOSES',
    'SERINGUES PRE-REMPLIES', 'SERINGUES PREREMPLIES',
    'SERINGUES PREREMPLIE', 'SERINGUES PREREMPLIES SECURISEES',
    'STYLOS PRE-REMPLIS', 'AMPOULES BUVABLES', 'SACHETS-DOSE', 'SACHETS DOSE',
}
CONTENT_TYPES = {
    'COMPRIME', 'COMPRIMES', 'COMPRIME PELLICULE', 'COMPRIMES PELLICULES',
    'GELULE', 'GELULES', 'CAPSULE', 'CAPSULES', 'SUPPOSITOIRE', 'SUPPOSITOIRES',
    'DOSE', 'DOSES',
}
COUNT = r'[1-9][0-9]*'
CONTAINER = re.compile(
    rf'(?:(?P<count>{COUNT}) |UN |UNE )?'
    rf'(?P<type>{"|".join(re.escape(s) for s in sorted(CONTAINERS, key=lambda s: (-len(s), s)))})'
    r'(?: DE (?P<tail>.+))?')
CONTENT = re.compile(rf'(?P<count>{COUNT}) (?P<type>{"|".join(sorted(CONTENT_TYPES, key=lambda s: (-len(s), s)))})')
MEASUREMENT = re.compile(rf'(?P<value>{NUMBER})\s*(?P<unit>ML|L|LITRE|LITRES|G|MG)')
VOLUME_UNITS = {'ML', 'L', 'LITRE', 'LITRES'}


class Form(NamedTuple):
    form_key: str | None = None
    form_normalized: str | None = None


class Presentation(NamedTuple):
    box_count: int | None = None
    container_type: str | None = None
    container_count: int | None = None
    content_count: int | None = None
    content_type: str | None = None
    volume_value: str | None = None
    volume_unit: str | None = None
    mass_value: str | None = None
    mass_unit: str | None = None
    presentation_status: Status = 'UNRESOLVED'


class FormPresentationSummary(NamedTuple):
    drugs: int
    curated_form_rows: int
    parsed: int
    missing: int
    unresolved: int


def normalize_form(value: str | None) -> Form:
    if value is None:
        return Form()
    key = ingredient_key(value)
    if key in PLACEHOLDERS:
        return Form()
    return Form(key, FORM_ALIASES.get(key, key if key in CURATED_FORMS else None))


def parse_presentation(value: str | None) -> Presentation:
    if value is None:
        return Presentation(presentation_status='MISSING')
    key = ingredient_key(value)
    if key in PLACEHOLDERS:
        return Presentation(presentation_status='MISSING')
    # One terminal full stop is accepted as part of the supported grammar.
    text = key.removesuffix('.').rstrip()
    box_count = None
    if text.startswith('BOITE DE '):
        box_count, text = 1, text[len('BOITE DE '):]
    elif text.startswith("BOITE D'UN "):
        box_count, text = 1, '1 ' + text[len("BOITE D'UN "):]
    elif text.startswith("BOITE D'UNE "):
        box_count, text = 1, '1 ' + text[len("BOITE D'UNE "):]
    if box_count is not None:
        if re.fullmatch(COUNT, text):
            return Presentation(box_count=1, content_count=int(text), presentation_status='PARSED')
        content = CONTENT.fullmatch(text)
        if content:
            return Presentation(box_count=1, content_count=int(content['count']),
                                content_type=content['type'], presentation_status='PARSED')
    container = CONTAINER.fullmatch(text)
    if container is None:
        return Presentation()
    container_type = container['type']
    count = container['count']
    if count is None and container_type not in SINGULAR_CONTAINERS:
        return Presentation()
    base = Presentation(box_count=box_count, container_type=container_type,
                        container_count=int(count) if count is not None else 1,
                        presentation_status='PARSED')
    tail = container['tail']
    if tail is None:
        return base
    content = CONTENT.fullmatch(tail)
    if content:
        return base._replace(content_count=int(content['count']), content_type=content['type'])
    measure = MEASUREMENT.fullmatch(tail)
    if measure is None:
        return Presentation()
    amount = decimal_text(measure['value'])
    if Decimal(amount) <= 0:
        return Presentation()
    unit = measure['unit']
    if unit in VOLUME_UNITS:
        return base._replace(volume_value=amount, volume_unit=unit)
    return base._replace(mass_value=amount, mass_unit=unit)


def normalize_form_presentations(database_path: Path, snapshot_id: str) -> FormPresentationSummary:
    with closing(sqlite3.connect(database_path.resolve().as_uri() + '?mode=rw', uri=True)) as connection:
        connection.execute('PRAGMA foreign_keys=ON')
        with connection:
            connection.execute('BEGIN')
            if connection.execute('SELECT 1 FROM ammps_snapshot WHERE id=?', (snapshot_id,)).fetchone() is None:
                raise ValueError(f'Snapshot not found: {snapshot_id}')
            connection.execute('''CREATE TABLE IF NOT EXISTS ammps_drug_form_normalized (
                ammps_drug_id INTEGER PRIMARY KEY REFERENCES ammps_drug(id) ON DELETE CASCADE,
                form_key TEXT,
                form_normalized TEXT,
                CHECK(form_normalized IS NULL OR form_key IS NOT NULL)
            )''')
            connection.execute('''CREATE TABLE IF NOT EXISTS ammps_drug_presentation_normalized (
                ammps_drug_id INTEGER PRIMARY KEY REFERENCES ammps_drug(id) ON DELETE CASCADE,
                box_count INTEGER CHECK(box_count > 0),
                container_type TEXT,
                container_count INTEGER CHECK(container_count > 0),
                content_count INTEGER CHECK(content_count > 0),
                content_type TEXT,
                volume_value TEXT,
                volume_unit TEXT,
                mass_value TEXT,
                mass_unit TEXT,
                presentation_status TEXT NOT NULL CHECK(presentation_status IN ('PARSED','MISSING','UNRESOLVED')),
                CHECK((container_type IS NULL) = (container_count IS NULL)),
                CHECK(content_type IS NULL OR content_count IS NOT NULL),
                CHECK((volume_value IS NULL) = (volume_unit IS NULL)),
                CHECK((mass_value IS NULL) = (mass_unit IS NULL)),
                CHECK(presentation_status = 'PARSED' OR
                    (box_count IS NULL AND container_type IS NULL AND container_count IS NULL
                     AND content_count IS NULL AND content_type IS NULL AND volume_value IS NULL
                     AND volume_unit IS NULL AND mass_value IS NULL AND mass_unit IS NULL))
            )''')
            for table in ('ammps_drug_form_normalized', 'ammps_drug_presentation_normalized'):
                connection.execute(f'DELETE FROM {table} WHERE ammps_drug_id IN '
                                   '(SELECT id FROM ammps_drug WHERE snapshot_id=?)', (snapshot_id,))
            rows: list[tuple[int, str | None, str | None]] = connection.execute(
                'SELECT id, forme, presentation FROM ammps_drug WHERE snapshot_id=? ORDER BY id',
                (snapshot_id,)).fetchall()
            curated = 0
            counts: dict[Status, int] = {'PARSED': 0, 'MISSING': 0, 'UNRESOLVED': 0}
            for drug_id, raw_form, raw_presentation in rows:
                form = normalize_form(raw_form)
                presentation = parse_presentation(raw_presentation)
                connection.execute('INSERT INTO ammps_drug_form_normalized VALUES (?, ?, ?)', (drug_id, *form))
                connection.execute('INSERT INTO ammps_drug_presentation_normalized VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                                   (drug_id, *presentation))
                curated += form.form_normalized is not None
                counts[presentation.presentation_status] += 1
            if connection.execute('PRAGMA foreign_key_check').fetchall():
                raise ValueError('Foreign-key integrity failure')
        return FormPresentationSummary(len(rows), curated, counts['PARSED'], counts['MISSING'], counts['UNRESOLVED'])
