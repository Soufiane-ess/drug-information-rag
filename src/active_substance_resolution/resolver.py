"""Read-only local resolution; commercial presentations are supporting evidence."""

from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
import re
import sqlite3
from typing import Literal

from drug_data_sync.ammps.normalization import NUMBER, UNITS, ingredient_key, normalize_ingredients


Source = Literal['AMMPS', 'RMMG', 'CNOPS', 'AMMPS_WITHDRAWN']
Status = Literal['RESOLVED', 'AMBIGUOUS', 'UNRESOLVED']
SOURCES: tuple[Source, ...] = ('AMMPS', 'RMMG', 'CNOPS', 'AMMPS_WITHDRAWN')
_UNIT_KEYS = sorted({ingredient_key(u) for u in UNITS}, key=lambda u: (-len(u), u))
DOSE_START = re.compile(rf'{NUMBER}\s*(?:{"|".join(re.escape(u) for u in _UNIT_KEYS)})(?=$|[\s/])')


@dataclass(frozen=True)
class Candidate:
    source: Source
    record_id: int | str
    name: str
    active_substances: tuple[str, ...]
    unresolved_reason: str | None
    snapshot_id: str | None = None
    group_id: int | None = None
    source_page: int | None = None
    source_html_id: str | None = None
    raw_active_ingredient: str | None = None
    generic_group: str | None = None
    group_identity_status: str | None = None
    dosage: str | None = None
    dosage_unit: str | None = None
    form: str | None = None
    presentation: str | None = None
    route: str | None = None
    withdrawn: bool = False
    amm_status: str | None = None
    commercialization_status: str | None = None


@dataclass(frozen=True)
class ResolutionResult:
    original_query: str
    status: Status
    active_substances: tuple[str, ...]
    source: Source | None
    withdrawn: bool
    candidates: tuple[Candidate, ...]
    withdrawal_evidence: tuple[Candidate, ...]
    reason: str


def usable(value: str | None) -> bool:
    return value is not None and ingredient_key(value) not in ('', '-', 'NA')


def name_keys(name: str, dosage_hint: str | None = None) -> tuple[str, ...]:
    """Exact comparison name and, if explicit, its pre-dosage commercial name.

    No arbitrary token prefix: BRAND does not match BRAND PLUS. A stored RMMG
    dosage hint permits unitless labels without inventing their missing units.
    """
    key = ingredient_key(name)
    boundaries: list[int] = []
    for match in re.finditer(r'\s+', key):
        tail = key[match.end():]
        explicit = DOSE_START.match(tail) is not None
        hint = ingredient_key(dosage_hint) if dosage_hint is not None and usable(dosage_hint) else None
        hinted = hint is not None and (tail == hint or tail.startswith(hint+' '))
        if explicit or hinted:
            boundaries.append(match.start())
    return (key, key[:min(boundaries)]) if boundaries else (key,)


def substance_identity(raw_parts: list[str | None], normalized: list[tuple[int, str]]) -> tuple[tuple[str, ...], str | None]:
    keys = tuple(sorted({ingredient_key(key) for _,key in normalized if usable(key)}))
    if not raw_parts or any(not usable(p) for p in raw_parts):
        return keys, 'MISSING_OR_PLACEHOLDER_INGREDIENT'
    if any('/' in (p or '') or '+' in (p or '') for p in raw_parts):
        return keys, 'UNSUPPORTED_INGREDIENT_SEPARATOR'
    expected = [(position, ingredient_key(raw)) for position,raw in enumerate(raw_parts,1) if raw is not None]
    actual = [(position, ingredient_key(key)) for position,key in normalized]
    if actual != expected:
        return keys, 'MISSING_OR_INCONSISTENT_INGREDIENT_PROJECTION'
    return keys, None


def table_exists(connection: sqlite3.Connection, name: str) -> bool:
    return connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(name,)).fetchone() is not None


class ActiveSubstanceResolver:
    """Load one immutable local view; construct again after imports/normalization."""

    def __init__(self, ammps_database: str | Path | None = None, cnops_database: str | Path | None = None,
                 *, snapshot_id: str | None = None) -> None:
        self._index: dict[Source, dict[str,list[Candidate]]] = {s:defaultdict(list) for s in SOURCES}
        self.snapshot_id: str | None = None
        if ammps_database is not None:
            self._load_ammps(Path(ammps_database),snapshot_id)
        if cnops_database is not None:
            self._load_cnops(Path(cnops_database))

    def _add(self, candidate: Candidate, dosage_hint: str | None = None) -> None:
        if usable(candidate.name):
            for key in dict.fromkeys(name_keys(candidate.name,dosage_hint)):
                self._index[candidate.source][key].append(candidate)

    def _load_ammps(self, database: Path, snapshot: str | None = None) -> None:
        with closing(sqlite3.connect(database.resolve().as_uri()+'?mode=ro',uri=True)) as c:
            c.row_factory = sqlite3.Row
            c.execute('PRAGMA query_only=ON')
            c.execute('BEGIN')
            if snapshot is None:
                latest = c.execute("""SELECT id FROM ammps_snapshot
                    ORDER BY julianday(created_at) DESC, created_at DESC, id DESC LIMIT 1""").fetchone()
                if latest is None:
                    raise ValueError('No AMMPS snapshots available in database')
                snapshot = str(latest['id'])
            elif c.execute('SELECT 1 FROM ammps_snapshot WHERE id=?',(snapshot,)).fetchone() is None:
                raise ValueError(f'Snapshot not found: {snapshot}')
            self.snapshot_id = snapshot
            ingredients: dict[int,list[tuple[int,str]]] = defaultdict(list)
            if table_exists(c,'ammps_active_ingredient_normalized'):
                for row in c.execute('''SELECT n.ammps_drug_id,n.position,n.ingredient_key FROM ammps_active_ingredient_normalized n
                    JOIN ammps_drug d ON d.id=n.ammps_drug_id WHERE d.snapshot_id=? ORDER BY n.ammps_drug_id,n.position''',(snapshot,)):
                    ingredients[row[0]].append((row[1],row[2]))
            for row in c.execute('SELECT * FROM ammps_drug WHERE snapshot_id=? ORDER BY id',(snapshot,)):
                raw = row['active_ingredient']
                keys, reason = substance_identity(raw.split('//') if raw is not None else [],ingredients[row['id']])
                withdrawn = (ingredient_key(row['amm_status'] or '') == 'AMM RETIREE'
                             or ingredient_key(row['commercialization_status'] or '') == 'RETIRE DU MARCHE')
                self._add(Candidate('AMMPS',row['id'],row['name'] or '',keys,reason,snapshot,
                    source_page=row['source_page'],source_html_id=row['source_html_id'],raw_active_ingredient=raw,
                    dosage=row['dosage'],form=row['forme'],presentation=row['presentation'],withdrawn=withdrawn,
                    amm_status=row['amm_status'],commercialization_status=row['commercialization_status']))
            group_ingredients: dict[int,list[tuple[int,str,str]]] = defaultdict(list)
            if table_exists(c,'ammps_generic_group_ingredient_normalized'):
                for row in c.execute('''SELECT n.ammps_generic_group_id,n.position,n.ingredient_raw,n.ingredient_key
                    FROM ammps_generic_group_ingredient_normalized n JOIN ammps_generic_group g ON g.id=n.ammps_generic_group_id
                    WHERE g.snapshot_id=? ORDER BY n.ammps_generic_group_id,n.position''',(snapshot,)):
                    group_ingredients[row[0]].append((row[1],row[2],row[3]))
            groups: dict[int,sqlite3.Row] = {}
            if table_exists(c,'ammps_generic_group_normalized'):
                groups = {r['ammps_generic_group_id']:r for r in c.execute('''SELECT n.* FROM ammps_generic_group_normalized n
                    JOIN ammps_generic_group g ON g.id=n.ammps_generic_group_id WHERE g.snapshot_id=?''',(snapshot,))}
            for row in c.execute('''SELECT m.*,g.generic_group,g.administration_route,g.source_page
                FROM ammps_generic_drug m JOIN ammps_generic_group g ON g.id=m.generic_group_id
                WHERE g.snapshot_id=? ORDER BY m.id''',(snapshot,)):
                children = group_ingredients[row['generic_group_id']]
                keys,reason = substance_identity([r[1] for r in children],[(r[0],r[2]) for r in children])
                group = groups.get(row['generic_group_id'])
                if group is None: reason = 'MISSING_GROUP_PROJECTION'
                dose = group['dosage_raw'] if group is not None else None
                self._add(Candidate('RMMG',row['id'],row['pharmaceutical_specialty'] or '',keys,reason,snapshot,
                    group_id=row['generic_group_id'],source_page=row['source_page'],generic_group=row['generic_group'],
                    group_identity_status=group['identity_status'] if group is not None else None,
                    dosage=dose,form=group['form_raw'] if group is not None else None,route=row['administration_route']),dose)
            for row in c.execute('SELECT * FROM ammps_withdrawn_drug WHERE snapshot_id=? ORDER BY id',(snapshot,)):
                raw = row['active_ingredient']
                normalized = normalize_ingredients(raw,None)
                keys,reason = substance_identity(raw.split('//') if raw is not None else [],
                                                 [(i.position,i.ingredient_key) for i in normalized])
                self._add(Candidate('AMMPS_WITHDRAWN',row['id'],row['name'] or '',keys,reason,snapshot,
                    source_page=row['source_page'],source_html_id=row['source_html_id'],raw_active_ingredient=raw,
                    dosage=row['dosage'],form=row['forme'],presentation=row['presentation'],withdrawn=True,
                    commercialization_status=row['commercialization_status']))

    def _load_cnops(self, database: Path) -> None:
        with closing(sqlite3.connect(database.resolve().as_uri()+'?mode=ro',uri=True)) as c:
            c.row_factory = sqlite3.Row
            c.execute('PRAGMA query_only=ON')
            c.execute('BEGIN')
            normalized: dict[str,list[tuple[int,str]]] = defaultdict(list)
            if table_exists(c,'cnops_active_ingredients_normalized'):
                for row in c.execute('SELECT cnops_code,position,ingredient_norm FROM cnops_active_ingredients_normalized ORDER BY cnops_code,position'):
                    normalized[row[0]].append((row[1],row[2]))
            raw: dict[str,list[str | None]] = defaultdict(list)
            for row in c.execute('SELECT cnops_code,ingredient FROM cnops_active_ingredients ORDER BY cnops_code,position'):
                raw[row[0]].append(row[1])
            for row in c.execute('SELECT * FROM cnops_drugs ORDER BY CODE'):
                keys,reason = substance_identity(raw[row['CODE']],normalized[row['CODE']])
                self._add(Candidate('CNOPS',row['CODE'],row['NOM'] or '',keys,reason,
                    raw_active_ingredient=row['DCI1'],dosage=row['DOSAGE1'],dosage_unit=row['UNITE_DOSAGE1'],
                    form=row['FORME'],presentation=row['PRESENTATION']))

    def available_queries(self) -> tuple[str, ...]:
        """Comparison-name corpus for local coverage auditing, including full labels."""
        return tuple(sorted({key for index in self._index.values() for key in index}))

    def _result(self, query: str, status: Status, substances: tuple[str,...], source: Source | None,
                visited: list[Candidate], reason: str) -> ResolutionResult:
        keys = {ingredient_key(query)}
        for candidate in visited:
            keys.update(name_keys(candidate.name,candidate.dosage if candidate.source=='RMMG' else None))
        # Also retain withdrawal evidence when the input was a full RMMG/CNOPS
        # label whose explicit pre-dosage name occurs in the withdrawn listing.
        evidence: dict[tuple[Source,int | str],Candidate] = {}
        for s in SOURCES:
            if s not in ('AMMPS','AMMPS_WITHDRAWN'): continue
            for key in sorted(keys):
                for candidate in self._index[s].get(key,[]):
                    if candidate.withdrawn: evidence[(s,candidate.record_id)] = candidate
        withdrawal = tuple(evidence.values())
        return ResolutionResult(query,status,substances,source,bool(withdrawal),tuple(visited),withdrawal,reason)

    def resolve(self, query: str) -> ResolutionResult:
        key = ingredient_key(query)
        visited: list[Candidate] = []
        identities: set[tuple[str,...]] = set()
        for source in SOURCES:
            candidates = self._index[source].get(key,[]) if usable(query) else []
            visited.extend(candidates)
            identities.update(c.active_substances for c in candidates if c.unresolved_reason is None)
            if len(identities)>1:
                return self._result(query,'AMBIGUOUS',(),source,visited,'CONFLICTING_ACTIVE_SUBSTANCE_SETS')
            if candidates and all(c.unresolved_reason is None for c in candidates):
                return self._result(query,'RESOLVED',next(iter(identities)),source,visited,'CONVERGENT_ACTIVE_SUBSTANCE_SET')
        return self._result(query,'UNRESOLVED',(),None,visited,'NO_COMPLETE_LOCAL_IDENTITY')
