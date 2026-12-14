"""Read CNOPS source records from XLSX and upsert them into SQLite."""

import logging
import math
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path

from openpyxl import load_workbook

from drug_data_sync.cnops.normalization import comparison_key, normalize_pharmaceutical_form
from drug_data_sync.cnops.presentation import PresentationResult, parse_presentation
from drug_data_sync.cnops.strength import StrengthResult, parse_strength
from drug_data_sync.cnops.derivation import derive_concentration


logger = logging.getLogger(__name__)


WORKSHEET_NAME = "Réf. des médicaments"
COLUMNS = (
    "CODE", "NOM", "DCI1", "DOSAGE1", "UNITE_DOSAGE1", "FORME",
    "PRESENTATION", "PPV", "PH", "PRIX_BR", "PRINCEPS_GENERIQUE",
    "TAUX_REMBOURSEMENT",
)
PRICE_COLUMNS = {"PPV", "PH", "PRIX_BR"}


@dataclass
class ImportResult:
    """Counts source rows processed, not the final size of the database."""

    imported_rows: int = 0
    skipped_rows: int = 0
    errors: list[str] = field(default_factory=list[str])


class CNOPSImporter:
    """Import CNOPS records; existing codes are updated, never deleted."""

    def __init__(self, database_path: str | Path) -> None:
        self.database_path = Path(database_path)

    def import_xlsx(self, xlsx_path: str | Path) -> ImportResult:
        """Reject invalid structure; skip and report invalid individual records.

        Successful rows are committed together. Database errors propagate and
        roll back the import rather than being reported as invalid source rows.
        """
        logger.info("Starting CNOPS import: source=%s database=%s", xlsx_path, self.database_path)
        try:
            workbook = load_workbook(xlsx_path, read_only=True, data_only=False)
        except Exception:
            logger.exception("Could not open CNOPS workbook: %s", xlsx_path)
            raise
        try:
            logger.debug("Workbook worksheets: %s", workbook.sheetnames)
            if WORKSHEET_NAME not in workbook.sheetnames:
                raise ValueError(f"Missing worksheet: {WORKSHEET_NAME!r}")
            worksheet = workbook[WORKSHEET_NAME]
            headers = next(worksheet.iter_rows(values_only=True), ())
            column_indexes = self._read_column_indexes(headers)
            logger.info("Validated CNOPS worksheet and columns: %s", WORKSHEET_NAME)
            result = ImportResult()
            logger.debug("Opening SQLite database: %s", self.database_path)
            with closing(sqlite3.connect(self.database_path)) as connection:
                connection.execute("PRAGMA foreign_keys = ON")
                with connection:
                    self._create_table(connection)
                    logger.debug("CNOPS source and ingredient tables are ready; starting row import")
                    for row_number, cells in enumerate(
                        worksheet.iter_rows(min_row=2), start=2
                    ):
                        if all(cell.value is None for cell in cells):
                            logger.debug("Ignoring blank worksheet row %d", row_number)
                            continue
                        try:
                            if any(cell.data_type in {"f", "e"} for cell in cells):
                                raise ValueError("Formula or Excel error cells are unsupported")
                            values = tuple(cells[index].value for index in column_indexes)
                            record = self._convert_row(values)
                        except ValueError as error:
                            result.skipped_rows += 1
                            result.errors.append(f"Row {row_number}: {error}")
                            logger.warning("Skipping worksheet row %d: %s", row_number, error)
                            continue
                        self._upsert_record(connection, record)
                        form = record[5]
                        presentation = record[6]
                        connection.execute(
                            "INSERT INTO cnops_normalized_fields (cnops_code, form_norm, "
                            "presentation_box_count, presentation_container_type, presentation_container_count, "
                            "presentation_content_type, presentation_content_count, "
                            "presentation_volume_value, presentation_volume_unit, "
                            "presentation_mass_value, presentation_mass_unit, presentation_status) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                            "ON CONFLICT(cnops_code) DO UPDATE SET form_norm = excluded.form_norm, "
                            "presentation_box_count = excluded.presentation_box_count, "
                            "presentation_container_type = excluded.presentation_container_type, "
                            "presentation_container_count = excluded.presentation_container_count, "
                            "presentation_content_type = excluded.presentation_content_type, "
                            "presentation_content_count = excluded.presentation_content_count, "
                            "presentation_volume_value = excluded.presentation_volume_value, "
                            "presentation_volume_unit = excluded.presentation_volume_unit, "
                            "presentation_mass_value = excluded.presentation_mass_value, "
                            "presentation_mass_unit = excluded.presentation_mass_unit, "
                            "presentation_status = excluded.presentation_status",
                            (record[0], normalize_pharmaceutical_form(None if form is None else str(form)),
                             *parse_presentation(None if presentation is None else str(presentation))),
                        )
                        self._replace_active_ingredients(connection, record)
                        self._replace_derived_ingredients(connection, str(record[0]))
                        result.imported_rows += 1
                        logger.debug("Upserted worksheet row %d: CODE=%s", row_number, record[0])
                        if result.imported_rows % 1000 == 0:
                            logger.info(
                                "CNOPS progress: imported=%d skipped=%d (not yet committed)",
                                result.imported_rows, result.skipped_rows,
                            )
            logger.info(
                "CNOPS import committed: imported=%d skipped=%d",
                result.imported_rows, result.skipped_rows,
            )
            return result
        except Exception:
            logger.exception("CNOPS import failed: source=%s database=%s", xlsx_path, self.database_path)
            raise
        finally:
            workbook.close()
            logger.debug("Closed CNOPS workbook: %s", xlsx_path)

    @staticmethod
    def _read_column_indexes(headers: tuple[object, ...]) -> list[int]:
        if len(headers) != len(COLUMNS) or set(headers) != set(COLUMNS):
            raise ValueError(f"Expected exactly these CNOPS columns: {', '.join(COLUMNS)}")
        return [headers.index(column) for column in COLUMNS]

    @staticmethod
    def _create_table(connection: sqlite3.Connection) -> None:
        # REAL for source prices; TEXT for identifiers and descriptive fields.
        fields = ["CODE TEXT PRIMARY KEY NOT NULL"]
        fields.extend(
            f"{column} {'REAL' if column in PRICE_COLUMNS else 'TEXT'}"
            for column in COLUMNS[1:]
        )
        connection.execute(f"CREATE TABLE IF NOT EXISTS cnops_drugs ({', '.join(fields)})")
        connection.execute(
            """CREATE TABLE IF NOT EXISTS cnops_active_ingredients (
                cnops_code TEXT NOT NULL REFERENCES cnops_drugs(CODE),
                position INTEGER NOT NULL CHECK (position >= 1),
                ingredient TEXT NOT NULL,
                strength TEXT,
                unit TEXT,
                PRIMARY KEY (cnops_code, position)
            )"""
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS cnops_normalized_fields (
                cnops_code TEXT PRIMARY KEY NOT NULL REFERENCES cnops_drugs(CODE)
            )"""
        )
        if "form_norm" not in {
            column[1] for column in connection.execute("PRAGMA table_info(cnops_normalized_fields)")
        }:
            connection.execute("ALTER TABLE cnops_normalized_fields ADD COLUMN form_norm TEXT")
        presentation_columns = (
            ("presentation_box_count", "INTEGER CHECK (presentation_box_count > 0)"),
            ("presentation_container_type", "TEXT"),
            ("presentation_container_count", "INTEGER CHECK (presentation_container_count > 0)"),
            ("presentation_content_type", "TEXT"),
            ("presentation_content_count", "INTEGER CHECK (presentation_content_count > 0)"),
            ("presentation_volume_value", "TEXT"), ("presentation_volume_unit", "TEXT"),
            ("presentation_mass_value", "TEXT"), ("presentation_mass_unit", "TEXT"),
            ("presentation_status", """TEXT NOT NULL DEFAULT 'UNRESOLVED'
                CHECK (presentation_status IN ('PARSED', 'MISSING', 'UNRESOLVED'))"""),
        )
        existing_fields = {
            column[1] for column in connection.execute("PRAGMA table_info(cnops_normalized_fields)")
        }
        for name, definition in presentation_columns:
            if name not in existing_fields:
                connection.execute(f"ALTER TABLE cnops_normalized_fields ADD COLUMN {name} {definition}")
        connection.execute(
            """CREATE TABLE IF NOT EXISTS cnops_active_ingredients_normalized (
                cnops_code TEXT NOT NULL,
                position INTEGER NOT NULL,
                ingredient_norm TEXT NOT NULL,
                PRIMARY KEY (cnops_code, position),
                FOREIGN KEY (cnops_code, position)
                    REFERENCES cnops_active_ingredients(cnops_code, position)
            )"""
        )
        # Additive extension also preserves projections in existing Phase 1 databases.
        strength_columns = (
            ("strength_value", "TEXT"),
            ("strength_unit", "TEXT"),
            ("strength_basis_value", "TEXT"),
            ("strength_basis_unit", "TEXT"),
            ("strength_status", """TEXT NOT NULL DEFAULT 'UNRESOLVED'
                CHECK (strength_status IN ('PARSED', 'MISSING', 'UNRESOLVED'))
                CHECK (strength_status != 'PARSED' OR
                    (strength_value IS NOT NULL AND strength_unit IS NOT NULL))
                CHECK (strength_status != 'MISSING' OR
                    (strength_value IS NULL AND strength_unit IS NULL AND
                     strength_basis_value IS NULL AND strength_basis_unit IS NULL))"""),
        )
        existing_columns = {
            column[1] for column in connection.execute(
                "PRAGMA table_info(cnops_active_ingredients_normalized)"
            )
        }
        for name, definition in strength_columns:
            if name not in existing_columns:
                connection.execute(
                    f"ALTER TABLE cnops_active_ingredients_normalized ADD COLUMN {name} {definition}"
                )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS cnops_active_ingredients_derived (
                cnops_code TEXT NOT NULL,
                position INTEGER NOT NULL,
                concentration_value TEXT,
                concentration_unit TEXT,
                concentration_basis_value TEXT,
                concentration_basis_unit TEXT,
                derivation_status TEXT NOT NULL CHECK (derivation_status IN ('DERIVED', 'UNRESOLVED')),
                derivation_reason TEXT NOT NULL,
                derivation_rule TEXT,
                PRIMARY KEY (cnops_code, position),
                FOREIGN KEY (cnops_code, position)
                    REFERENCES cnops_active_ingredients_normalized(cnops_code, position),
                CHECK ((derivation_status = 'DERIVED' AND concentration_value IS NOT NULL
                        AND concentration_unit IS NOT NULL AND concentration_basis_value IS NOT NULL
                        AND concentration_basis_unit IS NOT NULL AND derivation_rule IS NOT NULL)
                    OR (derivation_status = 'UNRESOLVED' AND concentration_value IS NULL
                        AND concentration_unit IS NULL AND concentration_basis_value IS NULL
                        AND concentration_basis_unit IS NULL AND derivation_rule IS NULL))
            )"""
        )

    @staticmethod
    def _ingredient_values(
        value: str | int | float | None, count: int, column: str, code: str
    ) -> list[str | None]:
        """Align only complete lists; never broadcast or guess partial values."""
        if value is None or not str(value).strip():
            return [None] * count
        text = str(value).strip()
        if count == 1:
            return [text]
        # A spaced slash separates units; compact slashes belong to units such
        # as MG/ML or G/100G. Ambiguous compact lists are not guessed.
        parts = re.split(r"\s+/\s+", text) if column == "UNITE_DOSAGE1" else text.split("/")
        if len(parts) != count:
            logger.warning(
                "CODE=%s: %s has %d values for %d ingredients; storing NULL for this field",
                code, column, len(parts), count,
            )
            return [None] * count
        return [part.strip() or None for part in parts]

    def _replace_active_ingredients(
        self, connection: sqlite3.Connection, record: tuple[str | int | float | None, ...]
    ) -> None:
        """Replace extracted ingredients and their projections in the import transaction."""
        code = str(record[0])
        connection.execute("DELETE FROM cnops_active_ingredients_derived WHERE cnops_code = ?", (code,))
        connection.execute(
            "DELETE FROM cnops_active_ingredients_normalized WHERE cnops_code = ?", (code,)
        )
        connection.execute("DELETE FROM cnops_active_ingredients WHERE cnops_code = ?", (code,))
        dci = record[2]
        if dci is None or not str(dci).strip():
            logger.warning("CODE=%s: missing DCI1; no active ingredient rows generated", code)
            return
        ingredients = [part.strip() for part in str(dci).split("/")]
        if any(not ingredient for ingredient in ingredients):
            logger.warning("CODE=%s: empty DCI1 segment; preserving description as one entry", code)
            ingredients = [str(dci).strip()]
        count = len(ingredients)
        strengths = self._ingredient_values(record[3], count, "DOSAGE1", code)
        units = self._ingredient_values(record[4], count, "UNITE_DOSAGE1", code)
        connection.executemany(
            "INSERT INTO cnops_active_ingredients "
            "(cnops_code, position, ingredient, strength, unit) VALUES (?, ?, ?, ?, ?)",
            [
                (code, position, ingredient, strength, unit)
                for position, (ingredient, strength, unit) in enumerate(
                    zip(ingredients, strengths, units), start=1
                )
            ],
        )
        connection.executemany(
            "INSERT INTO cnops_active_ingredients_normalized "
            "(cnops_code, position, ingredient_norm, strength_value, strength_unit, "
            "strength_basis_value, strength_basis_unit, strength_status) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (code, position, comparison_key(ingredient), *parse_strength(strength, unit))
                for position, (ingredient, strength, unit) in enumerate(
                    zip(ingredients, strengths, units), start=1
                )
            ],
        )

    @staticmethod
    def _replace_derived_ingredients(connection: sqlite3.Connection, code: str) -> None:
        """Read the stored normalized projections, keeping derived values separate."""
        medicine = connection.execute(
            "SELECT form_norm, presentation_box_count, presentation_container_type, "
            "presentation_container_count, presentation_content_type, presentation_content_count, "
            "presentation_volume_value, presentation_volume_unit, "
            "presentation_mass_value, presentation_mass_unit, presentation_status "
            "FROM cnops_normalized_fields WHERE cnops_code = ?", (code,),
        ).fetchone()
        ingredients = connection.execute(
            "SELECT position, ingredient_norm, strength_value, strength_unit, "
            "strength_basis_value, strength_basis_unit, strength_status "
            "FROM cnops_active_ingredients_normalized WHERE cnops_code = ? ORDER BY position", (code,),
        ).fetchall()
        presentation = PresentationResult(*medicine[1:])
        connection.executemany(
            "INSERT INTO cnops_active_ingredients_derived "
            "(cnops_code, position, concentration_value, concentration_unit, concentration_basis_value, "
            "concentration_basis_unit, derivation_status, derivation_reason, derivation_rule) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (code, row[0], *derive_concentration(row[1], StrengthResult(*row[2:]), medicine[0],
                                                    presentation, len(ingredients)))
                for row in ingredients
            ],
        )

    @staticmethod
    def _convert_row(values: tuple[object, ...]) -> tuple[str | int | float | None, ...]:
        code = values[0]
        if isinstance(code, str) and code.strip():
            identifier = code
        elif type(code) is int:
            identifier = str(code)
        elif type(code) is float and math.isfinite(code) and code.is_integer():
            identifier = str(int(code))
        else:
            raise ValueError("CODE must be a nonblank string or an integer-valued number")

        record: list[str | int | float | None] = [identifier]
        for column, value in zip(COLUMNS[1:], values[1:]):
            if isinstance(value, bool) or (
                value is not None and not isinstance(value, (str, int, float))
            ):
                raise ValueError(f"Unsupported value in {column}: {type(value).__name__}")
            if isinstance(value, float) and not math.isfinite(value):
                raise ValueError(f"Non-finite number in {column}")
            # Keep source text intact; do not parse percentages or normalize names.
            record.append(value)
        return tuple(record)

    @staticmethod
    def _upsert_record(
        connection: sqlite3.Connection, record: tuple[str | int | float | None, ...]
    ) -> None:
        placeholders = ", ".join("?" for _ in COLUMNS)
        updates = ", ".join(f"{column} = excluded.{column}" for column in COLUMNS[1:])
        connection.execute(
            f"INSERT INTO cnops_drugs ({', '.join(COLUMNS)}) VALUES ({placeholders}) "
            f"ON CONFLICT(CODE) DO UPDATE SET {updates}",
            record,
        )
