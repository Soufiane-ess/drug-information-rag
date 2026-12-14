"""Import BDPM data, normalize compositions, or acquire the complete RCP corpus offline."""

import argparse
import json
from pathlib import Path
import sqlite3
import sys

import httpx

from drug_data_sync.bdpm.cis_repository import latest_cis_snapshot_id
from drug_data_sync.bdpm.importer import import_cis, import_compositions
from drug_data_sync.bdpm.normalization import normalize_snapshot
from drug_data_sync.bdpm.rcp_batch import run_rcp_batch
from drug_data_sync.bdpm.rcp_catalog import RcpDocumentCatalog
from drug_data_sync.bdpm.rcp_http import EmaHttpPolicy
from drug_data_sync.bdpm.rcp_ingestion import RcpDocumentIngester
from drug_data_sync.bdpm.rcp_maintenance import reset_rcp
from drug_data_sync.bdpm.rcp_progress import RcpProgress
from drug_data_sync.bdpm.rcp_resolver import RcpResolver


DEFAULT_BDPM_DATABASE = Path('ingested_data/bdpm.sqlite')


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    for command, description in (
        ('import', 'Import the eight-column CIS_COMPO file as RAW only.'),
        ('import-cis', 'Import the twelve-column CIS file as RAW only.'),
    ):
        importer = commands.add_parser(command, help=description)
        importer.add_argument('source_path', type=Path)
        importer.add_argument('database_path', type=Path)
        importer.add_argument('--snapshot', help='Shared version label; default is SHA-256 of this file')
        importer.add_argument('--encoding', default='cp1252', help='Strict source decoder (default: cp1252)')
    normalize = commands.add_parser('normalize', help='Build minimal compositions for one imported snapshot.')
    normalize.add_argument('database_path', type=Path)
    normalize.add_argument('--snapshot', required=True)
    corpus = commands.add_parser('ingest-rcp', help='Offline RCP acquisition for every CIS in a CIS_bdpm snapshot.')
    corpus.add_argument('database_path', type=Path, nargs='?', default=DEFAULT_BDPM_DATABASE,
                        help='BDPM database (default: ingested_data/bdpm.sqlite; run from project root)')
    corpus.add_argument('--snapshot', help='Override snapshot (default: latest with CIS_bdpm.txt provenance)')
    corpus.add_argument('--missing-only', action='store_true', help='Reuse validated acquisitions in this snapshot by source URL')
    corpus.add_argument('--no-progress', action='store_true', help='Disable stderr progress output')
    corpus.add_argument('--ema-minimum-interval', type=float, default=0.2,
                        help='Minimum seconds between all EMA HTTP starts (default: 0.2; experimental)')
    corpus.add_argument('--ema-workers', type=int, default=5, help='EMA concurrency (default: 5)')
    corpus.add_argument('--queue-capacity', type=int, default=32, help='Capacity of each pipeline FIFO (default: 32)')
    corpus.add_argument('--ema-max-backoff', type=float, default=300.0)
    corpus.add_argument('--ema-fallback-delay', type=float, default=60.0)
    corpus.add_argument('--ema-max-attempts', type=int, default=3)
    corpus.add_argument('--ema-retry-status', type=int, default=429)
    selection = corpus.add_mutually_exclusive_group()
    selection.add_argument('--limit', type=int, help='Smoke test: first N CIS in CIS order (N > 0)')
    selection.add_argument('--cis', action='append', help='Smoke test: exact snapshot CIS; repeatable')
    reset = commands.add_parser('reset-rcp', help='Explicitly empty all RCP history after backing up the database.')
    reset.add_argument('database_path', type=Path)
    reset.add_argument('--backup', type=Path, required=True, help='New backup file; existing files are refused')
    reset.add_argument('--confirm-reset-rcp', action='store_true', required=True,
                       help='Confirm deletion of all associations, acquisitions and RAW RCP documents')
    args = parser.parse_args()
    try:
        if args.command == 'reset-rcp':
            removed = reset_rcp(args.database_path, args.backup, confirmed=args.confirm_reset_rcp)
            print(json.dumps({'backup': str(args.backup), 'deleted_rows': removed,
                              'foreign_key_check': 'ok', 'integrity_check': 'ok'}, indent=2))
            return 0
        if args.command == 'ingest-rcp':
            if not args.database_path.is_file():
                raise ValueError(f'BDPM database does not exist: {args.database_path}')
            snapshot_id = args.snapshot if args.snapshot is not None else latest_cis_snapshot_id(args.database_path)
            ema_policy = EmaHttpPolicy(minimum_interval=args.ema_minimum_interval,
                fallback_delay=args.ema_fallback_delay, max_attempts=args.ema_max_attempts,
                retry_status=args.ema_retry_status, max_concurrency=args.ema_workers,
                max_backoff=args.ema_max_backoff)
            catalog = RcpDocumentCatalog(args.database_path)
            with httpx.Client() as client:
                report = run_rcp_batch(resolver=RcpResolver(client), ingester=RcpDocumentIngester(
                    client, catalog, snapshot_id=snapshot_id, ema_policy=ema_policy, missing_only=args.missing_only,
                    progress=None if args.no_progress else RcpProgress(sys.stderr),
                    ema_workers=args.ema_workers, queue_capacity=args.queue_capacity), limit=args.limit, cis_ids=args.cis)
            print(report.to_json())
            return int(bool(report.ingestion.failures) or any(result.error is not None for result in report.resolutions))
        if args.command in ('import', 'import-cis'):
            import_source = import_cis if args.command == 'import-cis' else import_compositions
            result = import_source(args.source_path, args.database_path,
                                         snapshot_id=args.snapshot, encoding=args.encoding)
        else:
            result = normalize_snapshot(args.database_path, args.snapshot)
    except (OSError, ValueError, LookupError, sqlite3.Error) as error:
        parser.exit(1, f'BDPM {args.command} failed: {error}\n')
    print(json.dumps(result._asdict(), ensure_ascii=False, sort_keys=True, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
