"""Snapshot-scoped, one-to-one RMMG commercial-identity links; no pharma inference."""

from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path
import sqlite3
from typing import Literal, NamedTuple


MATCH_METHOD = 'COMMERCIAL_IDENTITY_WS_UPPER_EXACT_EPI_V1'
MatchStatus = Literal['MATCHED', 'NOT_MATCHED', 'AMBIGUOUS', 'PLACEHOLDER']


class Drug(NamedTuple):
    id: int
    name: str | None
    dosage: str | None
    forme: str | None
    presentation: str | None
    epi: str | None


class Member(NamedTuple):
    id: int
    pharmaceutical_specialty: str | None
    epi: str | None


class Link(NamedTuple):
    ammps_generic_drug_id: int
    ammps_drug_id: int | None
    match_method: str | None
    match_status: MatchStatus


class LinkSummary(NamedTuple):
    members: int
    matched: int
    not_matched: int
    ambiguous: int
    placeholder: int


def comparison_identity(value: str) -> str:
    """Layout and case only: no accent, punctuation, unit or pharmaceutical aliases."""
    return ' '.join(value.split()).upper()


def usable(value: str | None) -> bool:
    # Marker recognition only; EPI values themselves are compared verbatim.
    return value is not None and comparison_identity(value) not in ('', '-', 'NA')


def commercial_identity(drug: Drug) -> str:
    return ' '.join(value or '' for value in (drug.name, drug.dosage, drug.forme, drug.presentation))


def load_sources(connection: sqlite3.Connection, snapshot: str) -> tuple[list[Drug], list[Member]]:
    if connection.execute('SELECT 1 FROM ammps_snapshot WHERE id=?', (snapshot,)).fetchone() is None:
        raise ValueError(f'Snapshot not found: {snapshot}')
    drugs = [Drug(*row) for row in connection.execute('''SELECT id,name,dosage,forme,presentation,epi
        FROM ammps_drug WHERE snapshot_id=? ORDER BY id''', (snapshot,))]
    members = [Member(*row) for row in connection.execute('''SELECT m.id,m.pharmaceutical_specialty,m.epi
        FROM ammps_generic_drug m JOIN ammps_generic_group g ON g.id=m.generic_group_id
        WHERE g.snapshot_id=? ORDER BY m.id''', (snapshot,))]
    return drugs, members


def classify(drugs: list[Drug], members: list[Member]) -> list[Link]:
    main: dict[tuple[str, str], list[int]] = defaultdict(list)
    directory: dict[tuple[str, str], list[int]] = defaultdict(list)
    for drug in drugs:
        if usable(drug.name) and usable(drug.epi):
            assert drug.epi is not None
            main[(comparison_identity(commercial_identity(drug)), drug.epi)].append(drug.id)
    for member in members:
        if usable(member.pharmaceutical_specialty) and usable(member.epi):
            assert member.pharmaceutical_specialty is not None and member.epi is not None
            directory[(comparison_identity(member.pharmaceutical_specialty), member.epi)].append(member.id)
    links: list[Link] = []
    for member in members:
        status: MatchStatus = 'NOT_MATCHED'
        target = None
        if not usable(member.pharmaceutical_specialty):
            status = 'PLACEHOLDER'
        elif usable(member.epi):
            assert member.pharmaceutical_specialty is not None and member.epi is not None
            key = comparison_identity(member.pharmaceutical_specialty), member.epi
            candidates = main.get(key, [])
            if candidates:
                if len(candidates) == len(directory[key]) == 1:
                    status, target = 'MATCHED', candidates[0]
                else:
                    status = 'AMBIGUOUS'
        links.append(Link(member.id, target, MATCH_METHOD if status == 'MATCHED' else None, status))
    return links


def link_generic_drugs(database: Path, snapshot: str) -> LinkSummary:
    with closing(sqlite3.connect(database.resolve().as_uri() + '?mode=rw', uri=True)) as connection:
        connection.execute('PRAGMA foreign_keys=ON')
        with connection:
            connection.execute('BEGIN')
            drugs, members = load_sources(connection, snapshot)
            links = classify(drugs, members)
            connection.execute('''CREATE TABLE IF NOT EXISTS ammps_generic_drug_link (
                ammps_generic_drug_id INTEGER PRIMARY KEY REFERENCES ammps_generic_drug(id) ON DELETE CASCADE,
                ammps_drug_id INTEGER UNIQUE REFERENCES ammps_drug(id) ON DELETE CASCADE,
                match_method TEXT,
                match_status TEXT NOT NULL CHECK(match_status IN ('MATCHED','NOT_MATCHED','AMBIGUOUS','PLACEHOLDER')),
                CHECK((match_status='MATCHED' AND ammps_drug_id IS NOT NULL AND match_method IS NOT NULL)
                   OR (match_status!='MATCHED' AND ammps_drug_id IS NULL AND match_method IS NULL))
            )''')
            connection.execute('''DELETE FROM ammps_generic_drug_link WHERE ammps_generic_drug_id IN
                (SELECT m.id FROM ammps_generic_drug m JOIN ammps_generic_group g ON g.id=m.generic_group_id
                 WHERE g.snapshot_id=?)''', (snapshot,))
            connection.executemany('INSERT INTO ammps_generic_drug_link VALUES (?,?,?,?)', links)
            if connection.execute('PRAGMA foreign_key_check').fetchall():
                raise ValueError('Foreign-key integrity failure')
        counts = Counter(link.match_status for link in links)
        return LinkSummary(len(links), counts['MATCHED'], counts['NOT_MATCHED'],
                           counts['AMBIGUOUS'], counts['PLACEHOLDER'])
