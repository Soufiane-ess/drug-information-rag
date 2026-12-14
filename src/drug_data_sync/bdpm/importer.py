"""Lossless CIS and CIS_COMPO imports with snapshot-scoped file provenance."""

from contextlib import closing
from datetime import datetime, timezone
import hashlib
from io import StringIO
from pathlib import Path
import sqlite3
from typing import NamedTuple


RAW_COLUMNS = (
    'cis', 'form', 'substance_code', 'substance',
    'strength', 'strength_basis', 'composition_type', 'component_number',
)
CIS_COLUMNS = (
    'cis', 'name', 'form', 'route', 'authorization_status', 'procedure_type',
    'commercialization_status', 'authorization_date', 'availability_status',
    'european_authorization_number', 'holder', 'enhanced_monitoring',
)


class ImportSummary(NamedTuple):
    snapshot_id: str
    rows: int
    source_sha256: str


def create_schema(connection: sqlite3.Connection) -> None:
    """Create/migrate inside the caller's transaction, with foreign keys enabled.

    Legacy snapshot fields describe the first imported file. Per-file provenance
    is authoritative for collision detection once multiple files share a snapshot.
    """
    connection.execute('''CREATE TABLE IF NOT EXISTS bdpm_snapshot (
        id TEXT PRIMARY KEY NOT NULL,
        created_at TEXT NOT NULL,
        source_path TEXT NOT NULL,
        source_sha256 TEXT NOT NULL,
        encoding TEXT NOT NULL
    )''')
    legacy_metadata = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='bdpm_snapshot_source'").fetchone() is None
    connection.execute('''CREATE TABLE IF NOT EXISTS bdpm_snapshot_source (
        snapshot_id TEXT NOT NULL REFERENCES bdpm_snapshot(id) ON DELETE CASCADE,
        source_file TEXT NOT NULL,
        source_path TEXT NOT NULL,
        source_sha256 TEXT NOT NULL,
        encoding TEXT NOT NULL,
        PRIMARY KEY(snapshot_id, source_file)
    )''')
    if legacy_metadata:
        # Before this table existed, every BDPM import was a CIS_COMPO file.
        connection.execute('''INSERT INTO bdpm_snapshot_source
            SELECT id, 'CIS_COMPO_bdpm.txt', source_path, source_sha256, encoding FROM bdpm_snapshot''')

    fields = ', '.join(f'{name} TEXT NOT NULL' for name in RAW_COLUMNS)
    old_columns = {r[1] for r in connection.execute('PRAGMA table_info(bdpm_cis_compo_raw)')}
    if 'source_line' in old_columns or 'cis_raw' in old_columns:
        # Rebuild to remove the UNIQUE(snapshot_id, source_line) constraint too.
        # Preserve technical IDs and the existing projection across DROP's FK cascade.
        has_working = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='bdpm_compositions'").fetchone() is not None
        working = connection.execute('SELECT * FROM bdpm_compositions').fetchall() if has_working else []
        connection.execute(f'''CREATE TABLE bdpm_cis_compo_raw_new (
            id INTEGER PRIMARY KEY,
            snapshot_id TEXT NOT NULL REFERENCES bdpm_snapshot(id) ON DELETE CASCADE,
            {fields}
        )''')
        source_columns = ', '.join(f'{name}_raw' if f'{name}_raw' in old_columns else name for name in RAW_COLUMNS)
        connection.execute(f'''INSERT INTO bdpm_cis_compo_raw_new
            SELECT id, snapshot_id, {source_columns} FROM bdpm_cis_compo_raw''')
        connection.execute('DROP TABLE bdpm_cis_compo_raw')
        connection.execute('ALTER TABLE bdpm_cis_compo_raw_new RENAME TO bdpm_cis_compo_raw')
        if working:
            connection.executemany('INSERT INTO bdpm_compositions VALUES (?, ?, ?, ?, ?)', working)
    else:
        connection.execute(f'''CREATE TABLE IF NOT EXISTS bdpm_cis_compo_raw (
            id INTEGER PRIMARY KEY,
            snapshot_id TEXT NOT NULL REFERENCES bdpm_snapshot(id) ON DELETE CASCADE,
            {fields}
        )''')
    connection.execute('''CREATE INDEX IF NOT EXISTS bdpm_raw_snapshot_cis
        ON bdpm_cis_compo_raw(snapshot_id, cis)''')
    cis_fields = ', '.join(f'{name} TEXT NOT NULL' for name in CIS_COLUMNS)
    connection.execute(f'''CREATE TABLE IF NOT EXISTS bdpm_cis_raw (
        id INTEGER PRIMARY KEY,
        snapshot_id TEXT NOT NULL REFERENCES bdpm_snapshot(id) ON DELETE CASCADE,
        {cis_fields},
        UNIQUE(snapshot_id, cis)
    )''')


def _import_file(source_path: Path, database_path: Path, *, source_file: str, table: str,
                 columns: tuple[str, ...], snapshot_id: str | None, encoding: str) -> ImportSummary:
    source_path = source_path.resolve()
    body = source_path.read_bytes()
    digest = hashlib.sha256(body).hexdigest()
    selected = digest if snapshot_id is None else snapshot_id
    if not selected.strip():
        raise ValueError('snapshot_id must not be blank')
    rows: list[tuple[str, ...]] = []
    # No CSV quoting, field trimming, route splitting or date/status interpretation.
    for line_number, line in enumerate(StringIO(body.decode(encoding), newline=''), 1):
        fields = tuple(line.removesuffix('\n').removesuffix('\r').split('\t'))
        if len(fields) != len(columns):
            raise ValueError(f'Source line {line_number}: expected {len(columns)} tab-separated fields, got {len(fields)}')
        rows.append(fields)
    if not rows:
        raise ValueError(f'The BDPM source {source_file} is empty')

    database_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(database_path)) as connection:
        connection.execute('PRAGMA foreign_keys = ON')
        with connection:
            connection.execute('BEGIN')
            create_schema(connection)
            existing = connection.execute('''SELECT source_sha256, encoding FROM bdpm_snapshot_source
                WHERE snapshot_id=? AND source_file=?''', (selected, source_file)).fetchone()
            if existing is not None and existing != (digest, encoding):
                raise ValueError(f'Snapshot {selected!r} / {source_file} already refers to different source bytes or encoding')
            connection.execute('''INSERT OR IGNORE INTO bdpm_snapshot
                (id, created_at, source_path, source_sha256, encoding) VALUES (?, ?, ?, ?, ?)''',
                (selected, datetime.now(timezone.utc).isoformat(), str(source_path), digest, encoding))
            if existing is None:
                connection.execute('INSERT INTO bdpm_snapshot_source VALUES (?, ?, ?, ?, ?)',
                                   (selected, source_file, str(source_path), digest, encoding))
            # SQLite allocates technical keys. No positional/source-line association,
            # and no promise of retaining IDs when a source is reimported.
            connection.execute(f'DELETE FROM {table} WHERE snapshot_id=?', (selected,))
            connection.executemany(
                f'INSERT INTO {table} (snapshot_id, {", ".join(columns)}) '
                f'VALUES ({", ".join("?" for _ in range(1 + len(columns)))})',
                ((selected, *fields) for fields in rows))
            if connection.execute('PRAGMA foreign_key_check').fetchall():
                raise ValueError('Foreign-key integrity failure')
    return ImportSummary(selected, len(rows), digest)


def import_compositions(source_path: Path, database_path: Path, *,
                        snapshot_id: str | None = None, encoding: str = 'cp1252') -> ImportSummary:
    """Import CIS_COMPO RAW; replace only this snapshot's dependent projection."""
    return _import_file(source_path, database_path, source_file='CIS_COMPO_bdpm.txt',
                        table='bdpm_cis_compo_raw', columns=RAW_COLUMNS,
                        snapshot_id=snapshot_id, encoding=encoding)


def import_cis(source_path: Path, database_path: Path, *,
               snapshot_id: str | None = None, encoding: str = 'cp1252') -> ImportSummary:
    """Import the twelve untouched CIS fields; never modify composition rows."""
    return _import_file(source_path, database_path, source_file='CIS_bdpm.txt',
                        table='bdpm_cis_raw', columns=CIS_COLUMNS,
                        snapshot_id=snapshot_id, encoding=encoding)
