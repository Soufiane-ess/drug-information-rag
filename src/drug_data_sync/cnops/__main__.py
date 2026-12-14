"""Command-line entry point for source data imports."""

import argparse
import logging
import sqlite3
from pathlib import Path
from zipfile import BadZipFile

from openpyxl.utils.exceptions import InvalidFileException

from drug_data_sync.cnops.importer import CNOPSImporter


logger = logging.getLogger(__name__)


def main() -> int:
    parser = argparse.ArgumentParser(description="Import medicine source data into SQLite.")
    commands = parser.add_subparsers(dest="command", required=True)
    cnops = commands.add_parser("import", help="Import a CNOPS XLSX workbook.")
    cnops.add_argument("xlsx_path", type=Path, help="Path to the CNOPS XLSX workbook.")
    cnops.add_argument("database_path", type=Path, help="Destination SQLite database.")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    try:
        args.database_path.parent.mkdir(parents=True, exist_ok=True)
        result = CNOPSImporter(args.database_path).import_xlsx(args.xlsx_path)
    except (OSError, ValueError, sqlite3.Error, BadZipFile, InvalidFileException) as error:
        logger.error("Import failed: %s", error)
        return 1

    logger.info("Imported: %d; skipped: %d", result.imported_rows, result.skipped_rows)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
