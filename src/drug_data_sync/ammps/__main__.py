"""Acquire AMMPS snapshots, import source data, or create normalized projections."""

import argparse
import json
import logging
from pathlib import Path
import sqlite3

import httpx

from drug_data_sync.ammps.downloader import SnapshotDownloader, SnapshotError, USER_AGENT
from drug_data_sync.ammps.importer import import_snapshot
from drug_data_sync.ammps.normalization import normalize_snapshot
from drug_data_sync.ammps.form_presentation import normalize_form_presentations
from drug_data_sync.ammps.generic_linking import link_generic_drugs
from drug_data_sync.ammps.generic_normalization import normalize_generic_groups


logger = logging.getLogger(__name__)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    download = commands.add_parser("download", help="Acquire a raw HTML snapshot from AMMPS.")
    download.add_argument("--root", type=Path, default=Path("raw_data/ammps/snapshots"))
    download.add_argument("--resume", type=Path, help="Resume an incomplete snapshot directory")
    download.add_argument("--page-limit", type=int,
                          help="Acquire at most this many pages per source; keep full expected counts")
    importer = commands.add_parser("import", help="Import a local HTML snapshot into SQLite.")
    importer.add_argument("snapshot_path", type=Path)
    importer.add_argument("database_path", type=Path)
    normalize = commands.add_parser("normalize-ingredients", help="Project main-list ingredients and strengths.")
    normalize.add_argument("database_path", type=Path)
    normalize.add_argument("--snapshot", required=True, help="Structured AMMPS snapshot ID")
    forms = commands.add_parser("normalize-forms-presentations", help="Project main-list forms and presentations.")
    forms.add_argument("database_path", type=Path)
    forms.add_argument("--snapshot", required=True, help="Structured AMMPS snapshot ID")
    links = commands.add_parser("link-generics", help="Link RMMG members by unique commercial identity and exact EPI.")
    links.add_argument("database_path", type=Path)
    links.add_argument("--snapshot", required=True, help="Structured AMMPS snapshot ID")
    groups = commands.add_parser("normalize-generic-groups", help="Project explicit pharmaceutical identities from RMMG labels.")
    groups.add_argument("database_path", type=Path)
    groups.add_argument("--snapshot", required=True, help="Structured AMMPS snapshot ID")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    if args.command == "normalize-generic-groups":
        try:
            group_summary = normalize_generic_groups(args.database_path, args.snapshot)
        except (OSError, ValueError, sqlite3.Error) as error:
            parser.exit(1, f"Generic-group normalization failed: {error}\n")
        print(json.dumps(group_summary._asdict(), indent=2))
        return 0

    if args.command == "link-generics":
        try:
            link_summary = link_generic_drugs(args.database_path, args.snapshot)
        except (OSError, ValueError, sqlite3.Error) as error:
            parser.exit(1, f"Generic linking failed: {error}\n")
        print(json.dumps(link_summary._asdict(), indent=2))
        return 0

    if args.command == "normalize-forms-presentations":
        try:
            form_summary = normalize_form_presentations(args.database_path, args.snapshot)
        except (OSError, ValueError, sqlite3.Error) as error:
            parser.exit(1, f"Form/presentation normalization failed: {error}\n")
        print(json.dumps(form_summary._asdict(), indent=2))
        return 0

    if args.command == "normalize-ingredients":
        try:
            summary = normalize_snapshot(args.database_path, args.snapshot)
        except (OSError, ValueError, sqlite3.Error) as error:
            parser.exit(1, f"Normalization failed: {error}\n")
        print(json.dumps(summary._asdict(), indent=2))
        return 0

    if args.command == "import":
        try:
            report = import_snapshot(args.snapshot_path, args.database_path)
        except (OSError, ValueError, sqlite3.Error) as error:
            parser.exit(1, f"Import failed: {error}\n")
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return 0

    if args.page_limit is not None and args.page_limit < 1:
        parser.error("--page-limit must be positive")
    try:
        with httpx.Client(headers={"User-Agent": USER_AGENT}, timeout=30.0, follow_redirects=False,
                          limits=httpx.Limits(max_keepalive_connections=0)) as client:
            directory = SnapshotDownloader(client).acquire(args.root, resume=args.resume, page_limit=args.page_limit)
    except (SnapshotError, OSError, ValueError) as error:
        logger.error("Snapshot stopped: %s", error)
        return 1
    except KeyboardInterrupt:
        logger.error("Snapshot interrupted; resume the incomplete directory shown in the log")
        return 130
    status = json.loads((directory / "manifest.json").read_text())["status"]
    logger.info("Snapshot %s: %s", status, directory)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
