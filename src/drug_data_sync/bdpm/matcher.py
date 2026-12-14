"""Snapshot-scoped, exact therapeutic-set matching using explicit BDPM SA/FT rows."""

from collections import defaultdict
from collections.abc import Collection
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
import sqlite3
from typing import Literal

from drug_data_sync.ammps.normalization import ingredient_key


MatchStatus = Literal['COMPATIBLE', 'NO_CANDIDATES', 'NO_COMPATIBLE_CIS', 'ATYPICAL_STRUCTURE']
CandidateStatus = Literal['COMPATIBLE', 'COMPOSITION_MISMATCH', 'ATYPICAL_STRUCTURE']
IssueCode = Literal['CONFLICTING_FORM_REPRESENTATIONS', 'UNEXPECTED_COMPOSITION_TYPE', 'MISSING_WORKING_ROWS']


@dataclass(frozen=True)
class BdpmComponentComposition:
    component_number: int
    sa_keys: tuple[str, ...]
    ft_keys: tuple[str, ...]
    therapeutic_keys: tuple[str, ...]


@dataclass(frozen=True)
class BdpmFormComposition:
    form: str
    sa_keys: tuple[str, ...]
    ft_keys: tuple[str, ...]
    raw_ids: tuple[int, ...]


@dataclass(frozen=True)
class BdpmStructureIssue:
    code: IssueCode
    component_number: int | None
    raw_ids: tuple[int, ...]
    unexpected_types: tuple[str, ...] = ()
    forms: tuple[BdpmFormComposition, ...] = ()


@dataclass(frozen=True)
class BdpmCisDiagnostic:
    cis: str
    status: CandidateStatus
    nominal_therapeutic_keys: tuple[str, ...]
    missing_requested_keys: tuple[str, ...]
    extra_therapeutic_keys: tuple[str, ...]
    components: tuple[BdpmComponentComposition, ...]
    issues: tuple[BdpmStructureIssue, ...]


@dataclass(frozen=True)
class BdpmCompositionMatchResult:
    snapshot_id: str
    requested_substances: tuple[str, ...]
    normalized_keys: tuple[str, ...]
    status: MatchStatus
    compatible_cis: tuple[str, ...]
    diagnostics: tuple[BdpmCisDiagnostic, ...]


@dataclass(frozen=True)
class _Row:
    id: int
    key: str
    nature: str
    component: int


def _request_key(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError('Every substance must be a string')
    key = ingredient_key(value)
    if not key:
        raise ValueError('Substances must not normalize to an empty key')
    return key


class BdpmCompositionMatcher:
    """Open a fresh read transaction per match; never combine snapshot versions.

    Multiple compatible CIS are returned without ranking. The input must already
    be a resolved substance collection, not a medicine name or unresolved identity.
    """

    def __init__(self, database: str | Path, *, snapshot_id: str) -> None:
        if not snapshot_id.strip():
            raise ValueError('snapshot_id must not be blank')
        self.database = Path(database)
        self.snapshot_id = snapshot_id

    def match(self, substances: Collection[str]) -> BdpmCompositionMatchResult:
        if isinstance(substances, (str, bytes)) or not substances:
            raise ValueError('Provide a nonempty collection of substance strings, not a single string')
        keys = tuple(sorted({_request_key(s) for s in substances}))
        # Keep original values, including duplicates; matching uses normalized sets.
        requested = tuple(sorted(substances))
        with closing(sqlite3.connect(self.database.resolve().as_uri() + '?mode=ro', uri=True)) as connection:
            connection.execute('PRAGMA query_only=ON')
            connection.execute('BEGIN')
            if connection.execute('SELECT 1 FROM bdpm_snapshot WHERE id=?', (self.snapshot_id,)).fetchone() is None:
                raise ValueError(f'Snapshot not found: {self.snapshot_id}')
            if connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='bdpm_compositions'").fetchone() is None:
                raise ValueError('BDPM working projection is missing; normalize the selected snapshot first')
            if connection.execute('''SELECT 1 FROM bdpm_cis_compo_raw r
                JOIN bdpm_compositions w ON w.id=r.id WHERE r.snapshot_id=? LIMIT 1''',
                                  (self.snapshot_id,)).fetchone() is None:
                raise ValueError('No working rows for selected snapshot; normalize it first')

            candidates: set[str] = set()
            # Stay under SQLite's traditional 999-variable limit even for large input sets.
            for start in range(0, len(keys), 400):
                batch = keys[start:start + 400]
                query = f'''SELECT DISTINCT w.cis FROM bdpm_compositions w
                    WHERE w.substance_key IN ({','.join('?' for _ in batch)})
                    AND w.composition_type IN ('SA', 'FT')
                    AND EXISTS (SELECT 1 FROM bdpm_cis_compo_raw r
                                WHERE r.id=w.id AND r.snapshot_id=?)'''
                candidates.update(row[0] for row in connection.execute(query, (*batch, self.snapshot_id)))
            ordered = sorted(candidates)
            rows: dict[str, list[_Row]] = defaultdict(list)
            missing: dict[str, list[int]] = defaultdict(list)
            for start in range(0, len(ordered), 400):
                batch = ordered[start:start + 400]
                # Start from all candidate RAW rows so a missing projected row cannot
                # silently shrink a candidate's full composition into an exact match.
                query = f'''SELECT r.cis, r.id,
                    w.substance_key, w.composition_type, w.component_number
                    FROM bdpm_cis_compo_raw r LEFT JOIN bdpm_compositions w ON w.id=r.id
                    WHERE r.snapshot_id=? AND r.cis IN ({','.join('?' for _ in batch)})
                    ORDER BY r.cis, r.id'''
                records: list[tuple[str, int, str | None, str | None, int | None]] = connection.execute(
                    query, (self.snapshot_id, *batch)).fetchall()
                for cis, row_id, key, nature, component in records:
                    if key is None or nature is None or component is None:
                        missing[cis].append(row_id)
                    else:
                        rows[cis].append(_Row(row_id, key, nature, component))
            diagnostics = tuple(self._validate(connection, cis, rows[cis], missing[cis], set(keys))
                                for cis in ordered)
        compatible = tuple(d.cis for d in diagnostics if d.status == 'COMPATIBLE')
        status: MatchStatus
        if compatible:
            status = 'COMPATIBLE'
        elif any(d.status == 'ATYPICAL_STRUCTURE' for d in diagnostics):
            status = 'ATYPICAL_STRUCTURE'
        elif diagnostics:
            status = 'NO_COMPATIBLE_CIS'
        else:
            status = 'NO_CANDIDATES'
        return BdpmCompositionMatchResult(self.snapshot_id, requested, keys, status, compatible, diagnostics)

    @staticmethod
    def _validate(connection: sqlite3.Connection, cis: str, rows: list[_Row], missing: list[int],
                  requested: set[str]) -> BdpmCisDiagnostic:
        grouped: dict[int, list[_Row]] = defaultdict(list)
        for row in rows:
            grouped[row.component].append(row)
        components: list[BdpmComponentComposition] = []
        issues: list[BdpmStructureIssue] = []
        if missing:
            issues.append(BdpmStructureIssue('MISSING_WORKING_ROWS', None, tuple(sorted(missing))))
        therapeutic: set[str] = set()
        for number, group in sorted(grouped.items()):
            sa = tuple(sorted({r.key for r in group if r.nature == 'SA'}))
            ft = tuple(sorted({r.key for r in group if r.nature == 'FT'}))
            nominal = ft or sa
            components.append(BdpmComponentComposition(number, sa, ft, nominal))
            therapeutic.update(nominal)
            unknown = tuple(sorted({r.nature for r in group if r.nature not in {'SA', 'FT'}}))
            if unknown:
                issues.append(BdpmStructureIssue('UNEXPECTED_COMPOSITION_TYPE', number,
                              tuple(r.id for r in group if r.nature in unknown), unknown))
            # RAW diagnosis is needed only where several identities share a component.
            # Forms are not used to filter/rank candidates or to infer equivalence.
            if len({r.key for r in group}) > 1:
                forms: dict[str, list[_Row]] = defaultdict(list)
                # Primary-key lookups only, bounded to this suspicious candidate group.
                for row in group:
                    form: str = connection.execute('SELECT form FROM bdpm_cis_compo_raw WHERE id=?',
                                                   (row.id,)).fetchone()[0]
                    forms[form].append(row)
                signatures = {tuple(sorted({(r.nature, r.key) for r in rs})) for rs in forms.values()}
                if len(signatures) > 1:
                    detail = tuple(BdpmFormComposition(
                        form, tuple(sorted({r.key for r in rs if r.nature == 'SA'})),
                        tuple(sorted({r.key for r in rs if r.nature == 'FT'})),
                        tuple(r.id for r in rs)) for form, rs in sorted(forms.items()))
                    issues.append(BdpmStructureIssue('CONFLICTING_FORM_REPRESENTATIONS', number,
                                  tuple(r.id for r in group), forms=detail))
        missing_keys = tuple(sorted(requested - therapeutic))
        extra_keys = tuple(sorted(therapeutic - requested))
        status: CandidateStatus = ('ATYPICAL_STRUCTURE' if issues else
                                   'COMPOSITION_MISMATCH' if missing_keys or extra_keys else 'COMPATIBLE')
        return BdpmCisDiagnostic(cis, status, tuple(sorted(therapeutic)), missing_keys, extra_keys,
                                 tuple(components), tuple(issues))
