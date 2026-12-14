"""Immutable RCP bytes and append-only provenance; reads never access the network."""

from contextlib import closing
from dataclasses import dataclass
import hashlib
from pathlib import Path
import sqlite3

from drug_data_sync.bdpm.rcp_normalization import (
    BDPM_HTML_NORMALIZATION_VERSION, PDF_NORMALIZATION_VERSION,
    normalize_bdpm_html, validate_pdf,
)


@dataclass(frozen=True)
class RcpAssociation:
    cis: str
    source_page_url: str
    source: str
    document_type: str
    language: str | None
    resolution_status: str
    resolution_reason: str
    document_cis: str | None = None
    relation_type: str = 'DIRECT'
    resolution_method: str = 'DIRECT_RCP'
    generic_group_id: str | None = None

    @property
    def requested_cis(self) -> str:
        return self.cis


@dataclass(frozen=True)
class RcpAcquisition:
    source_url: str
    response_url: str | None
    retrieved_at: str
    content_type: str | None
    sha256: str | None
    http_status: int | None
    error_code: str | None
    error_message: str | None
    normalized_sha256: str | None = None
    normalization_version: str | None = None
    normalization_error: str | None = None

    @property
    def raw_sha256(self) -> str | None:
        """Existing sha256 is the immutable HTTP-response hash."""
        return self.sha256

    @property
    def is_validated(self) -> bool:
        """Validation is established, independently of HTTP/RAW success or availability."""
        return (self.http_status == 200 and self.sha256 is not None
                and self.error_code is None and self.error_message is None
                and self.normalized_sha256 is not None and self.normalization_version is not None
                and self.normalization_error is None)


@dataclass(frozen=True)
class ReusableRcpAcquisition:
    id: int
    acquisition: RcpAcquisition


@dataclass(frozen=True)
class LocalRcpDocument:
    snapshot_id: str
    association: RcpAssociation
    acquisition: RcpAcquisition


@dataclass(frozen=True)
class RcpStoredDocument:
    cis: str
    sha256: str
    raw_bytes: int


@dataclass(frozen=True)
class RcpLogicalDocument:
    cis: str
    raw_sha256: str
    normalized_sha256: str
    normalization_version: str


SCHEMA = '''
CREATE TABLE IF NOT EXISTS bdpm_rcp_document_raw (
    sha256 TEXT PRIMARY KEY NOT NULL,
    content BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS bdpm_rcp_acquisition (
    id INTEGER PRIMARY KEY,
    snapshot_id TEXT NOT NULL REFERENCES bdpm_snapshot(id),
    source_url TEXT NOT NULL,
    response_url TEXT,
    retrieved_at TEXT NOT NULL,
    content_type TEXT,
    sha256 TEXT REFERENCES bdpm_rcp_document_raw(sha256),
    http_status INTEGER,
    error_code TEXT,
    error_message TEXT,
    CHECK ((sha256 IS NOT NULL AND error_code IS NULL AND error_message IS NULL)
        OR (sha256 IS NULL AND error_code IS NOT NULL AND error_message IS NOT NULL))
);
CREATE TABLE IF NOT EXISTS bdpm_rcp_association (
    acquisition_id INTEGER NOT NULL REFERENCES bdpm_rcp_acquisition(id),
    cis TEXT NOT NULL,
    source_page_url TEXT NOT NULL,
    source TEXT NOT NULL,
    document_type TEXT NOT NULL,
    language TEXT,
    resolution_status TEXT NOT NULL,
    resolution_reason TEXT NOT NULL
);
'''


class RcpDocumentCatalog:
    """Local-only catalog. Constructing/reading it neither creates nor migrates data.

    All successful versions remain visible; no implicit 'latest' document selection.
    Failures remain in history and can be retried by submitting the references again.
    """

    def __init__(self, database: str | Path) -> None:
        self.database = Path(database)

    def initialize(self, snapshot_id: str) -> None:
        """Batch-only schema initialization; an existing BDPM database is required."""
        with closing(sqlite3.connect(f'{self.database.resolve().as_uri()}?mode=rw', uri=True)) as connection, connection:
            connection.execute('PRAGMA foreign_keys=ON')
            if connection.execute("SELECT 1 FROM sqlite_master WHERE name='bdpm_snapshot'").fetchone() is None:
                raise ValueError('An existing BDPM snapshot database is required')
            if connection.execute('SELECT 1 FROM bdpm_snapshot WHERE id=?', (snapshot_id,)).fetchone() is None:
                raise ValueError(f'Unknown BDPM snapshot: {snapshot_id}')
            connection.executescript(SCHEMA)
            # Additive migration: old rows keep their implicit direct ownership.
            columns = {row[1] for row in connection.execute('PRAGMA table_info(bdpm_rcp_association)')}
            for name, declaration in (
                ('document_cis', 'TEXT'), ('relation_type', "TEXT NOT NULL DEFAULT 'DIRECT'"),
                ('resolution_method', "TEXT NOT NULL DEFAULT 'DIRECT_RCP'"), ('generic_group_id', 'TEXT')):
                if name not in columns:
                    connection.execute(f'ALTER TABLE bdpm_rcp_association ADD COLUMN {name} {declaration}')
            acquisition_columns = {row[1] for row in connection.execute('PRAGMA table_info(bdpm_rcp_acquisition)')}
            for name in ('normalized_sha256', 'normalization_version', 'normalization_error'):
                if name not in acquisition_columns:
                    connection.execute(f'ALTER TABLE bdpm_rcp_acquisition ADD COLUMN {name} TEXT')
            indexes = connection.execute('PRAGMA index_list(bdpm_rcp_acquisition)').fetchall()
            has_url_index = any(not index[4] and connection.execute(
                'SELECT name FROM pragma_index_info(?) ORDER BY seqno LIMIT 1', (index[1],)
            ).fetchone() == ('source_url',) for index in indexes)
            if not has_url_index:
                connection.execute('CREATE INDEX IF NOT EXISTS bdpm_rcp_acquisition_source_url '
                                   'ON bdpm_rcp_acquisition(source_url)')
            for table in ('bdpm_rcp_document_raw', 'bdpm_rcp_acquisition', 'bdpm_rcp_association'):
                for action in ('UPDATE', 'DELETE'):
                    connection.execute(f'''CREATE TRIGGER IF NOT EXISTS {table}_no_{action.lower()}
                        BEFORE {action} ON {table} BEGIN
                        SELECT RAISE(ABORT, 'RCP history is immutable'); END''')

    def record(self, snapshot_id: str, acquisition: RcpAcquisition,
               associations: tuple[RcpAssociation, ...], content: bytes | None) -> int:
        """Atomically append an acquisition and all associations, deduplicating by bytes."""
        if not associations:
            raise ValueError('An acquisition needs CIS associations')
        if content is not None and hashlib.sha256(content).hexdigest() != acquisition.sha256:
            raise ValueError('Content hash mismatch')
        if (content is None) != (acquisition.sha256 is None):
            raise ValueError('Content and SHA-256 must both be present or absent')
        if acquisition.normalized_sha256 is not None and (
                content is None or acquisition.normalization_version is None or acquisition.normalization_error is not None):
            raise ValueError('A normalized fingerprint requires RAW content, a version and no normalization error')
        if acquisition.normalization_error is not None and (content is None or acquisition.normalization_version is None):
            raise ValueError('A normalization failure requires RAW content and the attempted version')
        with closing(sqlite3.connect(f'{self.database.resolve().as_uri()}?mode=rw', uri=True)) as connection, connection:
            connection.execute('PRAGMA foreign_keys=ON')
            if content is not None:
                existing = connection.execute('SELECT content FROM bdpm_rcp_document_raw WHERE sha256=?',
                                              (acquisition.sha256,)).fetchone()
                if existing is not None and bytes(existing[0]) != content:
                    raise ValueError('Stored RAW content is corrupt; explicit repair is required')
                connection.execute('INSERT OR IGNORE INTO bdpm_rcp_document_raw VALUES (?, ?)',
                                   (acquisition.sha256, content))
            cursor = connection.execute('''INSERT INTO bdpm_rcp_acquisition
                (snapshot_id, source_url, response_url, retrieved_at, content_type, sha256,
                 http_status, error_code, error_message, normalized_sha256, normalization_version,
                 normalization_error) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                (snapshot_id, acquisition.source_url, acquisition.response_url, acquisition.retrieved_at,
                 acquisition.content_type, acquisition.sha256, acquisition.http_status,
                 acquisition.error_code, acquisition.error_message, acquisition.normalized_sha256,
                 acquisition.normalization_version, acquisition.normalization_error))
            connection.executemany('INSERT INTO bdpm_rcp_association VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                [(cursor.lastrowid, a.cis, a.source_page_url, a.source, a.document_type, a.language,
                  a.resolution_status, a.resolution_reason, a.document_cis or a.cis,
                  a.relation_type, a.resolution_method, a.generic_group_id) for a in associations])
        # Return only after the transaction context has committed successfully.
        assert cursor.lastrowid is not None
        return cursor.lastrowid

    def reusable_acquisition(self, source_url: str, *, snapshot_id: str) -> ReusableRcpAcquisition | None:
        """Look up the exact persisted URL within the selected snapshot, newest valid first.

        No CIS/source key or response-URL aliasing. Reads verify original bytes and
        current validation/fingerprint contracts; failures never hide older valid rows.
        """
        with closing(sqlite3.connect(f'{self.database.resolve().as_uri()}?mode=ro', uri=True)) as connection:
            normalization = self._normalization_columns(connection, include_error=True)
            rows = connection.execute(f'''SELECT r.id, r.source_url, r.response_url, r.retrieved_at,
                r.content_type, r.sha256, r.http_status, r.error_code, r.error_message, {normalization}
                FROM bdpm_rcp_acquisition r WHERE r.source_url=? AND r.snapshot_id=?
                ORDER BY r.retrieved_at DESC, r.id DESC''', (source_url, snapshot_id)).fetchall()
        for row in rows:
            acquisition = RcpAcquisition(*row[1:])
            if not acquisition.is_validated or acquisition.sha256 is None:
                continue
            try:
                content = self.read(acquisition.sha256)
                mime = (acquisition.content_type or '').split(';', 1)[0].strip().lower()
                if acquisition.normalization_version == PDF_NORMALIZATION_VERSION and mime == 'application/pdf':
                    validate_pdf(content)
                    expected = acquisition.sha256
                elif (acquisition.normalization_version == BDPM_HTML_NORMALIZATION_VERSION
                      and mime in ('text/html', 'application/xhtml+xml')):
                    expected = normalize_bdpm_html(content)
                else:
                    continue
                if expected == acquisition.normalized_sha256:
                    return ReusableRcpAcquisition(row[0], acquisition)
            except (KeyError, ValueError):
                # Missing/corrupt RAW, invalid content or a mismatched fingerprint: miss.
                continue
        return None

    def associate_existing(self, acquisition_id: int, *, snapshot_id: str,
                           associations: tuple[RcpAssociation, ...]) -> None:
        """Append only missing provenance rows; never duplicate the acquisition."""
        with closing(sqlite3.connect(f'{self.database.resolve().as_uri()}?mode=rw', uri=True)) as connection, connection:
            connection.execute('PRAGMA foreign_keys=ON')
            connection.execute('BEGIN IMMEDIATE')
            if connection.execute('SELECT 1 FROM bdpm_rcp_acquisition WHERE id=? AND snapshot_id=?',
                                  (acquisition_id, snapshot_id)).fetchone() is None:
                raise ValueError('Cached acquisition must belong to the selected snapshot')
            for a in associations:
                values = (acquisition_id, a.cis, a.source_page_url, a.source, a.document_type, a.language,
                          a.resolution_status, a.resolution_reason, a.document_cis or a.cis,
                          a.relation_type, a.resolution_method, a.generic_group_id)
                connection.execute('''INSERT INTO bdpm_rcp_association
                    SELECT ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ? WHERE NOT EXISTS (
                    SELECT 1 FROM bdpm_rcp_association WHERE acquisition_id IS ? AND cis IS ?
                    AND source_page_url IS ? AND source IS ? AND document_type IS ? AND language IS ?
                    AND resolution_status IS ? AND resolution_reason IS ? AND COALESCE(document_cis, cis) IS ?
                    AND relation_type IS ? AND resolution_method IS ? AND generic_group_id IS ?)''', values + values)

    def for_cis(self, cis: str, *, snapshot_id: str, include_failures: bool = False,
                validated_only: bool = False) -> tuple[LocalRcpDocument, ...]:
        """Audit history by default; validated_only excludes failed/unknown validation.

        Legacy captures remain readable but cannot establish normalized validation.
        Reads never normalize, migrate or fetch documents.
        """
        with closing(sqlite3.connect(f'{self.database.resolve().as_uri()}?mode=ro', uri=True)) as connection:
            columns = {row[1] for row in connection.execute('PRAGMA table_info(bdpm_rcp_association)')}
            provenance = ("COALESCE(a.document_cis, a.cis), a.relation_type, a.resolution_method, a.generic_group_id"
                          if 'document_cis' in columns else "a.cis, 'DIRECT', 'DIRECT_RCP', NULL")
            normalization = self._normalization_columns(connection, include_error=True)
            rows = connection.execute(f'''SELECT a.cis, a.source_page_url, a.source, a.document_type,
                a.language, a.resolution_status, a.resolution_reason, {provenance}, r.source_url, r.response_url,
                r.retrieved_at, r.content_type, r.sha256, r.http_status, r.error_code, r.error_message,
                {normalization}
                FROM bdpm_rcp_association a JOIN bdpm_rcp_acquisition r ON r.id=a.acquisition_id
                WHERE a.cis=? AND r.snapshot_id=? AND (r.sha256 IS NOT NULL OR ?)
                ORDER BY r.source_url, r.retrieved_at, r.id, a.rowid''', (cis, snapshot_id, include_failures)).fetchall()
        documents = tuple(LocalRcpDocument(snapshot_id, RcpAssociation(*row[:11]), RcpAcquisition(*row[11:]))
                          for row in rows)
        return tuple(item for item in documents if not validated_only or item.acquisition.is_validated)

    def inventory(self, *, snapshot_id: str) -> tuple[RcpStoredDocument, ...]:
        """Exactly one row per CIS/RAW hash, independent of normalization history."""
        with closing(sqlite3.connect(f'{self.database.resolve().as_uri()}?mode=ro', uri=True)) as connection:
            rows = connection.execute('''SELECT DISTINCT a.cis, d.sha256, length(d.content)
                FROM bdpm_rcp_association a
                JOIN bdpm_rcp_acquisition r ON r.id=a.acquisition_id
                JOIN bdpm_rcp_document_raw d ON d.sha256=r.sha256
                WHERE r.snapshot_id=? ORDER BY a.cis, d.sha256''', (snapshot_id,)).fetchall()
        return tuple(RcpStoredDocument(*row) for row in rows)

    def logical_inventory(self, *, snapshot_id: str) -> tuple[RcpLogicalDocument, ...]:
        """Validated CIS/RAW/logical associations; legacy unknowns are not inferred."""
        with closing(sqlite3.connect(f'{self.database.resolve().as_uri()}?mode=ro', uri=True)) as connection:
            normalization = self._normalization_columns(connection, include_error=True)
            rows = connection.execute(f'''SELECT DISTINCT a.cis, d.sha256, {normalization}
                FROM bdpm_rcp_association a
                JOIN bdpm_rcp_acquisition r ON r.id=a.acquisition_id
                JOIN bdpm_rcp_document_raw d ON d.sha256=r.sha256
                WHERE r.snapshot_id=? AND r.http_status=200
                AND r.error_code IS NULL AND r.error_message IS NULL
                ORDER BY a.cis, d.sha256''', (snapshot_id,)).fetchall()
        return tuple(RcpLogicalDocument(*row[:4]) for row in rows
                     if row[2] is not None and row[3] is not None and row[4] is None)

    @staticmethod
    def _normalization_columns(connection: sqlite3.Connection, *, include_error: bool = False) -> str:
        columns = {row[1] for row in connection.execute('PRAGMA table_info(bdpm_rcp_acquisition)')}
        names = ('normalized_sha256', 'normalization_version')
        if include_error:
            names += ('normalization_error',)
        return ', '.join('r.' + name if name in columns else 'NULL' for name in names)

    def read(self, sha256: str) -> bytes:
        """Read and verify original bytes; missing documents raise KeyError, never download."""
        with closing(sqlite3.connect(f'{self.database.resolve().as_uri()}?mode=ro', uri=True)) as connection:
            row = connection.execute('SELECT content FROM bdpm_rcp_document_raw WHERE sha256=?',
                                     (sha256,)).fetchone()
        if row is None:
            raise KeyError(sha256)
        content = bytes(row[0])
        if hashlib.sha256(content).hexdigest() != sha256:
            raise ValueError('Stored content hash mismatch')
        return content
