"""Read-only CIS metadata lookup; composition compatibility belongs to the matcher."""

from collections.abc import Collection
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
import sqlite3

from drug_data_sync.bdpm.importer import CIS_COLUMNS


@dataclass(frozen=True)
class BdpmCisCandidate:
    cis: str
    name: str
    form: str
    route: str
    authorization_status: str
    procedure_type: str
    commercialization_status: str
    authorization_date: str
    availability_status: str
    european_authorization_number: str
    holder: str
    enhanced_monitoring: str


@dataclass(frozen=True)
class BdpmCisLookupResult:
    snapshot_id: str
    candidates: tuple[BdpmCisCandidate, ...]
    missing_cis: tuple[str, ...]


def _cis_id(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError('CIS identifiers must be nonblank strings')
    return value


def latest_cis_snapshot_id(database: str | Path) -> str:
    """Use snapshot creation chronology, restricted to imported CIS source provenance."""
    with closing(sqlite3.connect(Path(database).resolve().as_uri() + '?mode=ro', uri=True)) as connection:
        row = connection.execute('''SELECT s.id FROM bdpm_snapshot s
            WHERE EXISTS (SELECT 1 FROM bdpm_snapshot_source source
                WHERE source.snapshot_id=s.id AND source.source_file='CIS_bdpm.txt')
            ORDER BY julianday(s.created_at) DESC, s.created_at DESC, s.id DESC LIMIT 1''').fetchone()
    if row is None:
        raise ValueError('No BDPM snapshot containing imported CIS_bdpm.txt is available')
    return str(row[0])


class BdpmCisRepository:
    """Retrieve exact RAW metadata within one snapshot, without filtering/ranking.

    get() and get_many() return lookup results, so missing CIS remain explicit.
    get_all() enumerates every imported CIS for offline corpus acquisition.
    Every call uses a fresh read transaction and verifies CIS source provenance,
    even for an empty batch. Pass match.compatible_cis with match.snapshot_id to
    enrich composition-compatible CIS; arbitrary IDs do not imply compatibility.
    """

    def __init__(self, database: str | Path, *, snapshot_id: str) -> None:
        if not snapshot_id.strip():
            raise ValueError('snapshot_id must not be blank')
        self.database = Path(database)
        self.snapshot_id = snapshot_id

    def get(self, cis: str) -> BdpmCisLookupResult:
        return self.get_many((cis,))

    def get_all(self) -> BdpmCisLookupResult:
        """Enumerate the complete CIS_bdpm population, ordered only for determinism."""
        return self._lookup(None)

    def get_many(self, cis_ids: Collection[str]) -> BdpmCisLookupResult:
        if isinstance(cis_ids, (str, bytes)):
            raise ValueError('Provide a collection of CIS strings; use get() for one CIS')
        requested = sorted({_cis_id(cis) for cis in cis_ids})
        return self._lookup(requested)

    def _lookup(self, requested: list[str] | None) -> BdpmCisLookupResult:
        candidates: list[BdpmCisCandidate] = []
        with closing(sqlite3.connect(self.database.resolve().as_uri() + '?mode=ro', uri=True)) as connection:
            connection.execute('PRAGMA query_only=ON')
            connection.execute('BEGIN')
            if connection.execute('SELECT 1 FROM bdpm_snapshot WHERE id=?', (self.snapshot_id,)).fetchone() is None:
                raise ValueError(f'Snapshot not found: {self.snapshot_id}')
            if connection.execute('''SELECT 1 FROM bdpm_snapshot_source
                WHERE snapshot_id=? AND source_file=?''', (self.snapshot_id, 'CIS_bdpm.txt')).fetchone() is None:
                raise ValueError(f'CIS_bdpm.txt has not been imported for snapshot {self.snapshot_id!r}')
            if requested is None:
                records = connection.execute(
                    f'SELECT {", ".join(CIS_COLUMNS)} FROM bdpm_cis_raw WHERE snapshot_id=? ORDER BY cis',
                    (self.snapshot_id,)).fetchall()
                return BdpmCisLookupResult(self.snapshot_id,
                                           tuple(BdpmCisCandidate(*row) for row in records), ())
            # The existing UNIQUE(snapshot_id, cis) index supports these bounded lookups.
            # Fetch only source metadata fields, never the technical RAW id.
            for start in range(0, len(requested), 400):
                batch = requested[start:start + 400]
                records = connection.execute(
                    f'SELECT {", ".join(CIS_COLUMNS)} FROM bdpm_cis_raw '
                    f'WHERE snapshot_id=? AND cis IN ({", ".join("?" for _ in batch)}) ORDER BY cis',
                    (self.snapshot_id, *batch)).fetchall()
                candidates.extend(BdpmCisCandidate(*row) for row in records)
        found = {candidate.cis for candidate in candidates}
        return BdpmCisLookupResult(self.snapshot_id, tuple(candidates),
                                   tuple(cis for cis in requested if cis not in found))
