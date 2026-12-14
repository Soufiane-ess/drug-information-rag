import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from openpyxl import Workbook

from drug_data_sync.cnops.importer import COLUMNS, WORKSHEET_NAME


class DrugDataSyncCLITests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.xlsx_path = Path(self.directory.name) / "cnops.xlsx"
        self.database_path = Path(self.directory.name) / "ingested-data" / "drugs.sqlite"

    def run_command(self, *arguments: str | Path) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "drug_data_sync.cnops", *map(str, arguments)],
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True,
            text=True,
            timeout=30,
        )

    def test_import_creates_parent_directory_and_reports_skipped_rows(self):
        workbook = Workbook()
        worksheet = workbook.create_sheet(WORKSHEET_NAME)
        del workbook["Sheet"]
        worksheet.append(COLUMNS)
        worksheet.append(["00123", "Example"])
        worksheet.append([None, "Missing code"])
        workbook.save(self.xlsx_path)
        workbook.close()

        for _ in range(2):
            result = self.run_command("import", self.xlsx_path, self.database_path)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("Imported: 1; skipped: 1", result.stderr)
            self.assertEqual(result.stdout, "")
            self.assertIn("Skipping worksheet row 3", result.stderr)
        with closing(sqlite3.connect(self.database_path)) as connection:
            self.assertEqual(
                connection.execute("SELECT CODE FROM cnops_drugs").fetchall(),
                [("00123",)],
            )

    def test_missing_workbook_returns_failure(self):
        result = self.run_command("import", self.xlsx_path, self.database_path)
        self.assertEqual(result.returncode, 1)
        self.assertIn("Import failed:", result.stderr)
        self.assertFalse(self.database_path.exists())

    def test_invalid_workbook_structure_returns_failure(self):
        workbook = Workbook()
        workbook.save(self.xlsx_path)
        workbook.close()
        result = self.run_command("import", self.xlsx_path, self.database_path)
        self.assertEqual(result.returncode, 1)
        self.assertIn("Missing worksheet", result.stderr)
        self.assertFalse(self.database_path.exists())

    def test_missing_arguments_returns_usage_error(self):
        result = self.run_command("import")
        self.assertEqual(result.returncode, 2)
        self.assertIn("usage:", result.stderr)

    def test_help(self):
        result = self.run_command("--help")
        self.assertEqual(result.returncode, 0)
        self.assertIn("import", result.stdout)


if __name__ == "__main__":
    unittest.main()
