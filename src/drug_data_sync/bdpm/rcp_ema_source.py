"""Verified local EMA bytes and catalogue provenance; no schema migration."""
from contextlib import closing
from pathlib import Path
import sqlite3

from .rcp_catalog import RcpDocumentCatalog


def read_ema_source(catalog_path: Path, raw_sha256: str) -> tuple[bytes, dict]:
    """Verify immutable bytes and preserve all catalogue provenance read-only."""
    raw = RcpDocumentCatalog(catalog_path).read(raw_sha256)
    with closing(sqlite3.connect(catalog_path.resolve().as_uri()+'?mode=ro', uri=True)) as db:
        db.row_factory = sqlite3.Row
        acquisitions = [dict(r) for r in db.execute('SELECT * FROM bdpm_rcp_acquisition WHERE sha256=? ORDER BY id', (raw_sha256,))]
        associations = [dict(r) for r in db.execute('''SELECT a.* FROM bdpm_rcp_association a
            JOIN bdpm_rcp_acquisition r ON r.id=a.acquisition_id WHERE r.sha256=?
            ORDER BY a.acquisition_id,a.cis''', (raw_sha256,))]
        if (not acquisitions or not associations
                or any(not a.get('source_url') or not a.get('snapshot_id') for a in acquisitions)
                or any(a['source'] != 'EMA' for a in associations)):
            raise ValueError('Missing or inconsistent EMA catalogue provenance')
        statuses = [dict(r) for r in db.execute('''SELECT DISTINCT c.cis,c.snapshot_id,
            c.authorization_status,c.commercialization_status,c.availability_status
            FROM bdpm_cis_raw c JOIN bdpm_rcp_acquisition r ON r.snapshot_id=c.snapshot_id
            JOIN bdpm_rcp_association a ON a.acquisition_id=r.id AND a.cis=c.cis
            WHERE r.sha256=? ORDER BY c.snapshot_id,c.cis''', (raw_sha256,))]
    return raw, dict(acquisitions=acquisitions, associations=associations, source_statuses=statuses)
