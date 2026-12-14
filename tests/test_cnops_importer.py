import sqlite3
import tempfile
import unittest
from collections import Counter
from contextlib import closing
from datetime import datetime
from pathlib import Path

from openpyxl import Workbook

from drug_data_sync.cnops.importer import CNOPSImporter
from drug_data_sync.cnops.normalization import comparison_key, normalize_pharmaceutical_form
from drug_data_sync.cnops.presentation import PresentationResult, parse_presentation
from drug_data_sync.cnops.strength import StrengthResult, parse_strength
from drug_data_sync.cnops.derivation import ConcentrationResult, derive_concentration


HEADERS = (
    "CODE", "NOM", "DCI1", "DOSAGE1", "UNITE_DOSAGE1", "FORME",
    "PRESENTATION", "PPV", "PH", "PRIX_BR", "PRINCEPS_GENERIQUE",
    "TAUX_REMBOURSEMENT",
)
ROW = (
    "001234", "Produit exemple", "Substance exemple", "500", "MG",
    "COMPRIME", "BOITE DE 20", 24.5, 18, None, "GENERIQUE", "70%",
)


class CNOPSImporterTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.xlsx_path = Path(self.directory.name) / "cnops.xlsx"
        self.database_path = Path(self.directory.name) / "drugs.sqlite"
        self.importer = CNOPSImporter(self.database_path)

    def write_workbook(self, rows, headers=HEADERS, sheet_name="Réf. des médicaments"):
        workbook = Workbook()
        worksheet = workbook.create_sheet(sheet_name)
        del workbook["Sheet"]
        worksheet.append(headers)
        for row in rows:
            worksheet.append(row)
        workbook.save(self.xlsx_path)
        workbook.close()

    def read_records(self):
        with closing(sqlite3.connect(self.database_path)) as connection:
            return connection.execute("SELECT * FROM cnops_drugs ORDER BY CODE").fetchall()

    def read_ingredients(self):
        with closing(sqlite3.connect(self.database_path)) as connection:
            return connection.execute(
                "SELECT * FROM cnops_active_ingredients ORDER BY cnops_code, position"
            ).fetchall()

    def read_normalized_ingredients(self):
        with closing(sqlite3.connect(self.database_path)) as connection:
            return connection.execute(
                "SELECT * FROM cnops_active_ingredients_normalized ORDER BY cnops_code, position"
            ).fetchall()

    def read_derivations(self):
        with closing(sqlite3.connect(self.database_path)) as connection:
            return connection.execute(
                "SELECT * FROM cnops_active_ingredients_derived ORDER BY cnops_code, position"
            ).fetchall()

    def read_normalized_fields(self):
        with closing(sqlite3.connect(self.database_path)) as connection:
            return connection.execute(
                "SELECT cnops_code, form_norm FROM cnops_normalized_fields ORDER BY cnops_code"
            ).fetchall()

    def read_presentations(self):
        with closing(sqlite3.connect(self.database_path)) as connection:
            return connection.execute(
                "SELECT cnops_code, presentation_box_count, presentation_container_type, "
                "presentation_container_count, presentation_content_type, presentation_content_count, "
                "presentation_volume_value, presentation_volume_unit, "
                "presentation_mass_value, presentation_mass_unit, presentation_status "
                "FROM cnops_normalized_fields ORDER BY cnops_code"
            ).fetchall()

    def assert_foreign_key_integrity(self):
        with closing(sqlite3.connect(self.database_path)) as connection:
            self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])

    def assert_consistent_projections(self):
        source = self.read_ingredients()
        normalized = self.read_normalized_ingredients()
        self.assertEqual(normalized, [
            (code, position, comparison_key(ingredient), *parse_strength(strength, unit))
            for code, position, ingredient, strength, unit in source
        ])
        self.assertEqual(len(normalized), len({row[:2] for row in normalized}))
        for row in normalized:
            value, unit, basis_value, basis_unit, status = row[3:]
            self.assertIn(status, {"PARSED", "MISSING", "UNRESOLVED"})
            if status == "PARSED":
                self.assertIsNotNone(value)
                self.assertIsNotNone(unit)
            elif status == "MISSING":
                self.assertEqual((value, unit, basis_value, basis_unit), (None, None, None, None))
        self.assertEqual(self.read_normalized_fields(), [
            (row[0], normalize_pharmaceutical_form(row[5])) for row in self.read_records()
        ])
        self.assertEqual(self.read_presentations(), [
            (row[0], *parse_presentation(row[6])) for row in self.read_records()
        ])
        forms = dict(self.read_normalized_fields())
        presentations = {row[0]: PresentationResult(*row[1:]) for row in self.read_presentations()}
        counts = Counter(row[0] for row in normalized)
        self.assertEqual(self.read_derivations(), [
            (code, position, *derive_concentration(ingredient, StrengthResult(*strength),
                forms[code], presentations[code], counts[code]))
            for code, position, ingredient, *strength in normalized
        ])
        self.assert_foreign_key_integrity()

    def test_creates_database_and_source_table(self):
        self.write_workbook([ROW])
        self.assertFalse(self.database_path.exists())
        self.importer.import_xlsx(self.xlsx_path)
        with closing(sqlite3.connect(self.database_path)) as connection:
            tables = connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
            columns = connection.execute("PRAGMA table_info(cnops_drugs)").fetchall()
            ingredient_columns = connection.execute(
                "PRAGMA table_info(cnops_active_ingredients)"
            ).fetchall()
            foreign_keys = connection.execute(
                "PRAGMA foreign_key_list(cnops_active_ingredients)"
            ).fetchall()
        self.assertEqual(set(tables), {
            ("cnops_drugs",), ("cnops_active_ingredients",),
            ("cnops_normalized_fields",), ("cnops_active_ingredients_normalized",),
            ("cnops_active_ingredients_derived",),
        })
        self.assertEqual(
            [(column[1], column[2], column[5]) for column in ingredient_columns],
            [("cnops_code", "TEXT", 1), ("position", "INTEGER", 2),
             ("ingredient", "TEXT", 0), ("strength", "TEXT", 0), ("unit", "TEXT", 0)],
        )
        self.assertEqual(foreign_keys[0][2:5], ("cnops_drugs", "cnops_code", "CODE"))
        self.assertEqual(tuple(column[1] for column in columns), HEADERS)
        self.assertEqual(columns[0][2], "TEXT")
        self.assertEqual(columns[0][5], 1)

    def test_normalized_schema_has_only_required_columns_and_foreign_keys(self):
        self.write_workbook([ROW])
        self.importer.import_xlsx(self.xlsx_path)
        with closing(sqlite3.connect(self.database_path)) as connection:
            for table, expected_columns, expected_foreign_keys in [
                ("cnops_normalized_fields",
                 [("cnops_code", "TEXT", 1, 1), ("form_norm", "TEXT", 0, 0),
                  ("presentation_box_count", "INTEGER", 0, 0),
                  ("presentation_container_type", "TEXT", 0, 0),
                  ("presentation_container_count", "INTEGER", 0, 0),
                  ("presentation_content_type", "TEXT", 0, 0),
                  ("presentation_content_count", "INTEGER", 0, 0),
                  ("presentation_volume_value", "TEXT", 0, 0),
                  ("presentation_volume_unit", "TEXT", 0, 0),
                  ("presentation_mass_value", "TEXT", 0, 0),
                  ("presentation_mass_unit", "TEXT", 0, 0),
                  ("presentation_status", "TEXT", 1, 0)],
                 [(0, 0, "cnops_drugs", "cnops_code", "CODE")]),
                ("cnops_active_ingredients_normalized",
                 [("cnops_code", "TEXT", 1, 1), ("position", "INTEGER", 1, 2),
                  ("ingredient_norm", "TEXT", 1, 0),
                  ("strength_value", "TEXT", 0, 0), ("strength_unit", "TEXT", 0, 0),
                  ("strength_basis_value", "TEXT", 0, 0), ("strength_basis_unit", "TEXT", 0, 0),
                  ("strength_status", "TEXT", 1, 0)],
                 [(0, 0, "cnops_active_ingredients", "cnops_code", "cnops_code"),
                  (0, 1, "cnops_active_ingredients", "position", "position")]),
            ]:
                with self.subTest(table=table):
                    columns = connection.execute(f"PRAGMA table_info({table})").fetchall()
                    self.assertEqual(
                        [(column[1], column[2], column[3], column[5]) for column in columns],
                        expected_columns,
                    )
                    foreign_keys = connection.execute(f"PRAGMA foreign_key_list({table})").fetchall()
                    self.assertEqual([key[:5] for key in foreign_keys], expected_foreign_keys)

    def test_normalized_schema_enforces_primary_and_foreign_keys(self):
        self.write_workbook([ROW, ("other-code", ROW[1], "A/B", *ROW[3:])])
        self.importer.import_xlsx(self.xlsx_path)
        with closing(sqlite3.connect(self.database_path)) as connection:
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("DELETE FROM cnops_active_ingredients_derived")
            # Isolate constraint checks from the projections created by ingestion.
            connection.execute("DELETE FROM cnops_active_ingredients_normalized")
            connection.execute(
                "INSERT INTO cnops_active_ingredients_normalized "
                "(cnops_code, position, ingredient_norm) VALUES (?, ?, ?)",
                (ROW[0], 1, "substance exemple"),
            )
            for statement, parameters in [
                ("INSERT INTO cnops_normalized_fields (cnops_code) VALUES (?)", (ROW[0],)),
                ("INSERT INTO cnops_normalized_fields (cnops_code) VALUES (?)", ("missing",)),
                ("INSERT INTO cnops_normalized_fields (cnops_code) VALUES (?)", (None,)),
                ("INSERT INTO cnops_active_ingredients_normalized "
                 "(cnops_code, position, ingredient_norm) VALUES (?, ?, ?)",
                 (ROW[0], 1, "duplicate")),
                ("INSERT INTO cnops_active_ingredients_normalized "
                 "(cnops_code, position, ingredient_norm) VALUES (?, ?, ?)",
                 ("missing", 1, "orphan")),
                # Position 2 exists for other-code, but not for this code.
                ("INSERT INTO cnops_active_ingredients_normalized "
                 "(cnops_code, position, ingredient_norm) VALUES (?, ?, ?)",
                 (ROW[0], 2, "wrong parent pair")),
                ("INSERT INTO cnops_active_ingredients_normalized "
                 "(cnops_code, position, ingredient_norm) VALUES (?, ?, ?)",
                 ("other-code", None, "missing position")),
                ("INSERT INTO cnops_active_ingredients_normalized "
                 "(cnops_code, position, ingredient_norm) VALUES (?, ?, ?)",
                 (None, 1, "missing code")),
                ("INSERT INTO cnops_active_ingredients_normalized "
                 "(cnops_code, position, ingredient_norm) VALUES (?, ?, ?)",
                 ("other-code", 1, None)),
                ("DELETE FROM cnops_drugs WHERE CODE = ?", (ROW[0],)),
                ("DELETE FROM cnops_active_ingredients WHERE cnops_code = ?", (ROW[0],)),
            ]:
                with self.subTest(statement=statement, parameters=parameters):
                    with self.assertRaises(sqlite3.IntegrityError):
                        connection.execute(statement, parameters)
            connection.executemany(
                "INSERT INTO cnops_active_ingredients_normalized "
                "(cnops_code, position, ingredient_norm) VALUES (?, ?, ?)",
                [("other-code", 1, "a"), ("other-code", 2, "b")],
            )
            self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_ingestion_creates_one_normalized_row_per_ingredient(self):
        rows = [
            ("A001", ROW[1], "PARACÉTAMOL", *ROW[3:]),
            ("A002", ROW[1], "PARACETAMOL", *ROW[3:]),
            ("A003", ROW[1], " chlorhydrate   de   lidocaïne / D’ALFUZOSINE ",
             "500/2.5", "MG / MG", *ROW[5:]),
        ]
        self.write_workbook(rows)
        self.importer.import_xlsx(self.xlsx_path)
        with closing(sqlite3.connect(self.database_path)) as connection:
            normalized = connection.execute(
                "SELECT cnops_code, position, ingredient_norm "
                "FROM cnops_active_ingredients_normalized ORDER BY cnops_code, position"
            ).fetchall()
            self.assertEqual(normalized, [
                ("A001", 1, "PARACETAMOL"),
                ("A002", 1, "PARACETAMOL"),
                ("A003", 1, "CHLORHYDRATE DE LIDOCAINE"),
                ("A003", 2, "D'ALFUZOSINE"),
            ])
            self.assertEqual(normalized, [
                (code, position, comparison_key(ingredient))
                for code, position, ingredient, _, _ in self.read_ingredients()
            ])
            self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertEqual(self.read_normalized_fields(), [(row[0], "COMPRIME") for row in rows])
        self.assertEqual(self.read_records(), rows)
        self.assertEqual(self.read_ingredients()[-2:], [
            ("A003", 1, "chlorhydrate   de   lidocaïne", "500", "MG"),
            ("A003", 2, "D’ALFUZOSINE", "2.5", "MG"),
        ])

    def test_form_projection_preserves_raw_values_and_replaces_stale_values(self):
        other = ("other-code", *ROW[1:])
        self.write_workbook([other])
        self.importer.import_xlsx(self.xlsx_path)
        for raw, expected in [
            ("  comprimé   pelliculé sécable  ", "COMPRIME PELLICULE SECABLE"),
            ("GELULE A LP", "GELULE LP"), ("GELULE LM", "GELULE LM"),
            (None, None), ("COMPRIME", "COMPRIME"), (" \t ", None),
            ("", None), ("POUDRE POUR SUSPENTION BUVABLE", "POUDRE POUR SUSPENSION BUVABLE"),
        ]:
            with self.subTest(raw=raw):
                row = (*ROW[:5], raw, *ROW[6:])
                self.write_workbook([row])
                for _ in range(2):
                    self.importer.import_xlsx(self.xlsx_path)
                    # Empty Excel strings are read back as NULL by openpyxl.
                    source = (*ROW[:5], None if raw == "" else raw, *ROW[6:])
                    self.assertEqual(self.read_records(), [source, other])
                    self.assertEqual(self.read_normalized_fields(), [
                        (ROW[0], expected), ("other-code", "COMPRIME"),
                    ])
                    self.assert_consistent_projections()

    def test_form_projection_exists_without_active_ingredients(self):
        row = (*ROW[:2], None, *ROW[3:5], "COMPRIME LP", *ROW[6:])
        self.write_workbook([row])
        with self.assertLogs("drug_data_sync.cnops.importer", level="WARNING"):
            self.importer.import_xlsx(self.xlsx_path)
        self.assertEqual(self.read_ingredients(), [])
        self.assertEqual(self.read_normalized_fields(), [(ROW[0], "COMPRIME LP")])
        self.assert_consistent_projections()

    def test_existing_key_only_projection_table_gains_nullable_form_column(self):
        with closing(sqlite3.connect(self.database_path)) as connection:
            self.importer._create_table(connection)
            connection.execute("DROP TABLE cnops_normalized_fields")
            connection.execute(
                "CREATE TABLE cnops_normalized_fields ("
                "cnops_code TEXT PRIMARY KEY NOT NULL REFERENCES cnops_drugs(CODE))"
            )
            connection.execute("INSERT INTO cnops_drugs (CODE, FORME) VALUES (?, ?)", ("old", "GELULE A LP"))
            connection.execute("INSERT INTO cnops_normalized_fields VALUES ('old')")
            connection.commit()
            for _ in range(2):
                self.importer._create_table(connection)
                self.assertEqual(connection.execute(
                    "SELECT cnops_code, form_norm FROM cnops_normalized_fields"
                ).fetchall(), [("old", None)])
            connection.commit()
        row = ("old", *ROW[1:5], "GELULE A LP", *ROW[6:])
        self.write_workbook([row])
        self.importer.import_xlsx(self.xlsx_path)
        self.assertEqual(self.read_normalized_fields(), [("old", "GELULE LP")])
        self.assert_consistent_projections()

    def test_form_projection_failure_rolls_back_source_and_all_projections(self):
        other = ("other-code", *ROW[1:])
        self.write_workbook([ROW, other])
        self.importer.import_xlsx(self.xlsx_path)
        before = (self.read_records(), self.read_ingredients(),
                  self.read_normalized_ingredients(), self.read_normalized_fields())
        with closing(sqlite3.connect(self.database_path)) as connection:
            connection.execute(
                "CREATE TRIGGER fail_form BEFORE INSERT ON cnops_normalized_fields "
                "WHEN NEW.form_norm = 'GELULE LP' BEGIN "
                "SELECT RAISE(ABORT, 'controlled form failure'); END"
            )
            connection.commit()
        changed_other = (*other[:3], "750", "MG", "COMPRIME LM", *other[6:])
        changed_target = (*ROW[:3], "100", "MG/5ML", "GELULE A LP", *ROW[6:])
        self.write_workbook([changed_other, changed_target])
        with self.assertLogs("drug_data_sync.cnops.importer", level="ERROR"):
            with self.assertRaisesRegex(sqlite3.IntegrityError, "controlled form failure"):
                self.importer.import_xlsx(self.xlsx_path)
        self.assertEqual((self.read_records(), self.read_ingredients(),
                          self.read_normalized_ingredients(), self.read_normalized_fields()), before)
        self.assert_consistent_projections()

    def test_presentation_reimport_rebuilds_fields_without_stale_quantities(self):
        for raw in ["1 BOITE 30 COMPRIME", "1 FLACON 60 ML", "1 TUBE 30 G",
                    "1 BOITE 1 FLACON 40 ML", "1 SERINGUE .5 ML", None, " \t ",
                    "1 FLACON 20 ML 1 SERINGUE PREREMPLIE 10 ML", "1 BOITE 1 FLACON"]:
            with self.subTest(raw=raw):
                row = (*ROW[:6], raw, *ROW[7:])
                self.write_workbook([row])
                for _ in range(2):
                    self.importer.import_xlsx(self.xlsx_path)
                    self.assertEqual(self.read_records(), [row])
                    self.assertEqual(self.read_presentations(), [(ROW[0], *parse_presentation(raw))])
                    self.assert_consistent_projections()

    def test_presentation_does_not_change_strength_or_use_other_source_fields(self):
        eloxatine = (
            "eloxatine", "ELOXATINE 5 MG/ML", "OXALIPLATINE", "200", "MG",
            "SOLUTION A DILUER POUR PERFUSION", "1 BOITE 1 FLACON 40 ML", *ROW[7:],
        )
        powder = ("powder", *eloxatine[1:5], "POUDRE POUR SOLUTION POUR PERFUSION", *eloxatine[6:])
        metal = ("metalyse", "METALYSE 10000 U", "TENECTEPLASE", "50", "MG",
                 "POUDRE ET SOLVANT POUR SOLUTION INJECTABLE",
                 "1 FLACON 20 ML 1 SERINGUE PREREMPLIE 10 ML", *ROW[7:])
        self.write_workbook([eloxatine, powder, metal])
        self.importer.import_xlsx(self.xlsx_path)
        self.assertEqual(self.read_presentations(), [
            ("eloxatine", *PresentationResult(1, "FLACON", 1, presentation_volume_value="40",
                                              presentation_volume_unit="ML", presentation_status="PARSED")),
            ("metalyse", *PresentationResult()),
            ("powder", *PresentationResult(1, "FLACON", 1, presentation_volume_value="40",
                                          presentation_volume_unit="ML", presentation_status="PARSED")),
        ])
        for code, _, _, value, unit, basis, basis_unit, status in self.read_normalized_ingredients():
            self.assertEqual((value, unit, basis, basis_unit, status),
                             ("50" if code == "metalyse" else "200", "MG", None, None, "PARSED"))
        self.assert_consistent_projections()

    def test_presentation_upgrade_preserves_existing_form_and_requires_reimport(self):
        with closing(sqlite3.connect(self.database_path)) as connection:
            self.importer._create_table(connection)
            connection.execute("DROP TABLE cnops_normalized_fields")
            connection.execute(
                "CREATE TABLE cnops_normalized_fields (cnops_code TEXT PRIMARY KEY NOT NULL "
                "REFERENCES cnops_drugs(CODE), form_norm TEXT)"
            )
            connection.execute("INSERT INTO cnops_drugs (CODE) VALUES ('old')")
            connection.execute("INSERT INTO cnops_normalized_fields VALUES ('old', 'GELULE LP')")
            connection.commit()
            for _ in range(2):
                self.importer._create_table(connection)
                self.assertEqual(self.read_normalized_fields(), [("old", "GELULE LP")])
                self.assertEqual(connection.execute(
                    "SELECT presentation_volume_value, presentation_status FROM cnops_normalized_fields"
                ).fetchall(), [(None, "UNRESOLVED")])
            connection.commit()
        self.write_workbook([("old", *ROW[1:6], "1 FLACON 60 ML", *ROW[7:])])
        self.importer.import_xlsx(self.xlsx_path)
        self.assert_consistent_projections()

    def test_presentation_write_failure_rolls_back_every_projection(self):
        first = (*ROW[:6], "1 FLACON 60 ML", *ROW[7:])
        other = ("other-code", *first[1:])
        self.write_workbook([first, other])
        self.importer.import_xlsx(self.xlsx_path)
        before = (self.read_records(), self.read_ingredients(), self.read_normalized_ingredients(),
                  self.read_normalized_fields(), self.read_presentations())
        with closing(sqlite3.connect(self.database_path)) as connection:
            connection.execute(
                "CREATE TRIGGER fail_presentation BEFORE INSERT ON cnops_normalized_fields "
                "WHEN NEW.presentation_volume_value = '40' BEGIN "
                "SELECT RAISE(ABORT, 'controlled presentation failure'); END"
            )
            connection.commit()
        self.write_workbook([
            ("other-code", *ROW[1:6], "1 TUBE 30 G", *ROW[7:]),
            (*ROW[:3], "200", "MG", "COMPRIME LP", "1 BOITE 1 FLACON 40 ML", *ROW[7:]),
        ])
        with self.assertLogs("drug_data_sync.cnops.importer", level="ERROR"):
            with self.assertRaisesRegex(sqlite3.IntegrityError, "controlled presentation failure"):
                self.importer.import_xlsx(self.xlsx_path)
        self.assertEqual((self.read_records(), self.read_ingredients(), self.read_normalized_ingredients(),
                          self.read_normalized_fields(), self.read_presentations()), before)
        self.assert_consistent_projections()

    def test_strength_schema_accepts_valid_statuses_and_text_values(self):
        self.write_workbook([ROW])
        self.importer.import_xlsx(self.xlsx_path)
        with closing(sqlite3.connect(self.database_path)) as connection:
            for status, value, unit, basis_value, basis_unit in [
                ("PARSED", "500", "MG", None, None),
                ("PARSED", "100", "MG", "5", "ML"),
                ("PARSED", "0.125", "MG", "1.5", "ML"),
                ("MISSING", None, None, None, None),
                ("UNRESOLVED", None, None, None, None),
                ("UNRESOLVED", "100", "MG", None, None),
            ]:
                with self.subTest(status=status, value=value, basis_value=basis_value):
                    connection.execute(
                        "UPDATE cnops_active_ingredients_normalized SET strength_status = ?, "
                        "strength_value = ?, strength_unit = ?, "
                        "strength_basis_value = ?, strength_basis_unit = ?",
                        (status, value, unit, basis_value, basis_unit),
                    )
                    self.assertEqual(connection.execute(
                        "SELECT strength_status, strength_value, strength_unit, "
                        "strength_basis_value, strength_basis_unit, "
                        "typeof(strength_value), typeof(strength_basis_value) "
                        "FROM cnops_active_ingredients_normalized"
                    ).fetchone(), (
                        status, value, unit, basis_value, basis_unit,
                        "null" if value is None else "text",
                        "null" if basis_value is None else "text",
                    ))
            self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_strength_schema_rejects_invalid_statuses_and_inconsistent_fields(self):
        self.write_workbook([ROW])
        self.importer.import_xlsx(self.xlsx_path)
        with closing(sqlite3.connect(self.database_path)) as connection:
            for status, value, unit, basis_value, basis_unit in [
                (None, None, None, None, None),
                ("UNKNOWN", None, None, None, None),
                ("parsed", "500", "MG", None, None),
                ("", None, None, None, None),
                ("PARSED", None, None, None, None),
                ("PARSED", None, "MG", None, None),
                ("PARSED", "500", None, None, None),
                ("MISSING", "500", None, None, None),
                ("MISSING", None, "MG", None, None),
                ("MISSING", None, None, "5", None),
                ("MISSING", None, None, None, "ML"),
            ]:
                with self.subTest(status=status, fields=(value, unit, basis_value, basis_unit)):
                    with self.assertRaises(sqlite3.IntegrityError):
                        connection.execute(
                            "UPDATE cnops_active_ingredients_normalized SET strength_status = ?, "
                            "strength_value = ?, strength_unit = ?, "
                            "strength_basis_value = ?, strength_basis_unit = ?",
                            (status, value, unit, basis_value, basis_unit),
                        )

    def test_ingestion_parses_associated_strengths_deterministically_on_reimport(self):
        rows = [
            ROW,
            ("missing", ROW[1], ROW[2], None, None, *ROW[5:]),
            ("multi", ROW[1], "A/B", "500/2.5", "MG / MG", *ROW[5:]),
        ]
        self.write_workbook(rows)
        first_normalized = None
        for _ in range(2):
            self.importer.import_xlsx(self.xlsx_path)
            normalized = self.read_normalized_ingredients()
            self.assertEqual(len(normalized), len(self.read_ingredients()))
            self.assertEqual(len(normalized), 4)
            self.assertEqual([row[:2] for row in normalized], [
                row[:2] for row in self.read_ingredients()
            ])
            self.assertEqual([row[3:] for row in normalized], [
                ("500", "MG", None, None, "PARSED"),
                (None, None, None, None, "MISSING"),
                ("500", "MG", None, None, "PARSED"),
                ("2.5", "MG", None, None, "PARSED"),
            ])
            if first_normalized is None:
                first_normalized = normalized
            else:
                self.assertEqual(normalized, first_normalized)
            self.assert_foreign_key_integrity()
        self.assertEqual(self.read_records(), sorted(rows))
        self.assertEqual(self.read_ingredients(), [
            (ROW[0], 1, ROW[2], "500", "MG"),
            ("missing", 1, ROW[2], None, None),
            ("multi", 1, "A", "500", "MG"), ("multi", 2, "B", "2.5", "MG"),
        ])

    def test_strength_parsing_respects_incomplete_associations_and_presentation_boundary(self):
        eloxatine = (
            "eloxatine", "ELOXATINE 5 MG/ML", "OXALIPLATINE", "200", "MG",
            "SOLUTION A DILUER POUR PERFUSION", "1 BOITE 1 FLACON 40 ML", *ROW[7:],
        )
        incomplete = ("incomplete", ROW[1], "A/B", "500", "MG / MG", *ROW[5:])
        slash = ("slash", "VENOFER", "FER", "100 / 5", "MG/ML", *ROW[5:])
        unknown = ("unknown", ROW[1], "A", "NA", "MG", *ROW[5:])
        self.write_workbook([eloxatine, incomplete, slash, unknown])
        with self.assertLogs("drug_data_sync.cnops.importer", level="WARNING"):
            self.importer.import_xlsx(self.xlsx_path)
        self.assertEqual(self.read_records(), [eloxatine, incomplete, slash, unknown])
        self.assertEqual(self.read_ingredients(), [
            ("eloxatine", 1, "OXALIPLATINE", "200", "MG"),
            ("incomplete", 1, "A", None, "MG"),
            ("incomplete", 2, "B", None, "MG"),
            ("slash", 1, "FER", "100 / 5", "MG/ML"),
            ("unknown", 1, "A", "NA", "MG"),
        ])
        self.assertEqual(self.read_normalized_ingredients(), [
            ("eloxatine", 1, "OXALIPLATINE", "200", "MG", None, None, "PARSED"),
            ("incomplete", 1, "A", None, None, None, None, "MISSING"),
            ("incomplete", 2, "B", None, None, None, None, "MISSING"),
            ("slash", 1, "FER", "100", "MG", "5", "ML", "PARSED"),
            ("unknown", 1, "A", None, None, None, None, "UNRESOLVED"),
        ])
        with closing(sqlite3.connect(self.database_path)) as connection:
            self.assertEqual(connection.execute(
                "SELECT typeof(strength_value), typeof(strength_basis_value) "
                "FROM cnops_active_ingredients_normalized WHERE cnops_code = 'slash'"
            ).fetchone(), ("text", "text"))
        self.assert_foreign_key_integrity()

    def test_strength_projection_reimport_transitions(self):
        for before, after in [
            (("500", "MG"), ("750", "MG")),
            (("500", "MG"), (None, "MG")),
            ((None, "MG"), ("500", "MG")),
            (("500", "MG"), ("NA / NA", "NA / NA")),
            (("NA / NA", "NA / NA"), ("500", "MG")),
            (("500", "MG"), ("100", "MG/5ML")),
            (("100", "MG/5ML"), ("500", "MG")),
            (("100", "MG/5ML"), (None, "MG")),
            (("100", "MG/5ML"), ("NA", "MG")),
        ]:
            with self.subTest(before=before, after=after):
                for strength, unit in (before, after):
                    row = (ROW[0], ROW[1], "PARACÉTAMOL", strength, unit, *ROW[5:])
                    self.write_workbook([row])
                    self.importer.import_xlsx(self.xlsx_path)
                    self.assertEqual(self.read_records(), [row])
                    self.assertEqual(self.read_ingredients(), [(ROW[0], 1, "PARACÉTAMOL", strength, unit)])
                    self.assertEqual(len(self.read_normalized_ingredients()), 1)
                    self.assert_consistent_projections()

    def test_strength_projections_follow_ingredient_count_changes(self):
        multi = (ROW[0], ROW[1], "PARACÉTAMOL / LIDOCAÏNE", "500 / 20", "MG / MG", *ROW[5:])
        single = (ROW[0], ROW[1], "PARACÉTAMOL", "750", "MG", *ROW[5:])
        for row, expected_source in [
            (multi, [(ROW[0], 1, "PARACÉTAMOL", "500", "MG"),
                     (ROW[0], 2, "LIDOCAÏNE", "20", "MG")]),
            (single, [(ROW[0], 1, "PARACÉTAMOL", "750", "MG")]),
            (multi, [(ROW[0], 1, "PARACÉTAMOL", "500", "MG"),
                     (ROW[0], 2, "LIDOCAÏNE", "20", "MG")]),
        ]:
            with self.subTest(dci=row[2]):
                self.write_workbook([row])
                self.importer.import_xlsx(self.xlsx_path)
                self.assertEqual(self.read_records(), [row])
                self.assertEqual(self.read_ingredients(), expected_source)
                self.assert_consistent_projections()

    def test_mixed_strength_projections_satisfy_schema_constraints_after_ingestion(self):
        rows = [
            ROW,
            ("compound", ROW[1], "A", "100", "MG/5ML", *ROW[5:]),
            ("missing", ROW[1], "B", None, "MG", *ROW[5:]),
            ("unresolved", ROW[1], "C", "NA", "MG", *ROW[5:]),
        ]
        self.write_workbook(rows)
        self.importer.import_xlsx(self.xlsx_path)
        self.assertEqual(Counter(row[-1] for row in self.read_normalized_ingredients()), {
            "PARSED": 2, "MISSING": 1, "UNRESOLVED": 1,
        })
        self.assert_consistent_projections()

    def test_existing_phase_one_database_gains_strength_fields_without_losing_rows(self):
        with closing(sqlite3.connect(self.database_path)) as connection:
            # Build a minimal Phase 1 database, including an existing projection.
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("CREATE TABLE cnops_drugs (CODE TEXT PRIMARY KEY NOT NULL)")
            connection.execute(
                "CREATE TABLE cnops_active_ingredients ("
                "cnops_code TEXT NOT NULL REFERENCES cnops_drugs(CODE), "
                "position INTEGER NOT NULL CHECK (position >= 1), "
                "ingredient TEXT NOT NULL, strength TEXT, unit TEXT, "
                "PRIMARY KEY (cnops_code, position))"
            )
            connection.execute(
                "CREATE TABLE cnops_active_ingredients_normalized ("
                "cnops_code TEXT NOT NULL, position INTEGER NOT NULL, ingredient_norm TEXT NOT NULL, "
                "PRIMARY KEY (cnops_code, position), FOREIGN KEY (cnops_code, position) "
                "REFERENCES cnops_active_ingredients(cnops_code, position))"
            )
            connection.execute("INSERT INTO cnops_drugs VALUES ('old')")
            connection.execute(
                "INSERT INTO cnops_active_ingredients VALUES ('old', 1, 'PARACÉTAMOL', '500', 'MG')"
            )
            connection.execute(
                "INSERT INTO cnops_active_ingredients_normalized VALUES ('old', 1, 'PARACETAMOL')"
            )
            connection.commit()
            for _ in range(2):
                self.importer._create_table(connection)
                connection.commit()
                self.assertEqual(connection.execute(
                    "SELECT * FROM cnops_active_ingredients_normalized"
                ).fetchall(), [("old", 1, "PARACETAMOL", None, None, None, None, "UNRESOLVED")])
                self.assertEqual(connection.execute(
                    "SELECT * FROM cnops_active_ingredients"
                ).fetchall(), [("old", 1, "PARACÉTAMOL", "500", "MG")])
                with self.assertRaises(sqlite3.IntegrityError):
                    connection.execute(
                        "UPDATE cnops_active_ingredients_normalized SET strength_status = 'PARSED'"
                    )
                self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_import_preserves_source_values_and_code_as_text(self):
        self.write_workbook([ROW, (12345, *ROW[1:])])
        result = self.importer.import_xlsx(self.xlsx_path)
        self.assertEqual(result.imported_rows, 2)
        self.assertEqual(result.skipped_rows, 0)
        self.assertEqual(result.errors, [])
        self.assertEqual(self.read_records(), [ROW, ("12345", *ROW[1:])])
        with closing(sqlite3.connect(self.database_path)) as connection:
            types = connection.execute("SELECT typeof(CODE) FROM cnops_drugs").fetchall()
        self.assertEqual(types, [("text",), ("text",)])

    def test_imports_5917_generated_records(self):
        # A synthetic fixture verifies volume, not the contents of the real dataset.
        self.write_workbook((str(index), *ROW[1:]) for index in range(5917))
        self.assertEqual(self.importer.import_xlsx(self.xlsx_path).imported_rows, 5917)
        self.assertEqual(len(self.read_records()), 5917)

    def test_reimport_is_idempotent(self):
        multi = (ROW[0], ROW[1], "PARACÉTAMOL / D’ALFUZOSINE", "500/2.5", "MG / MG", *ROW[5:])
        self.write_workbook([multi])
        self.importer.import_xlsx(self.xlsx_path)
        ingredients = self.read_ingredients()
        normalized = self.read_normalized_ingredients()
        self.assertEqual([row[:3] for row in normalized], [
            (ROW[0], 1, "PARACETAMOL"), (ROW[0], 2, "D'ALFUZOSINE"),
        ])
        self.assert_foreign_key_integrity()
        self.importer.import_xlsx(self.xlsx_path)
        self.assertEqual(self.read_records(), [multi])
        self.assertEqual(self.read_ingredients(), ingredients)
        self.assertEqual(self.read_normalized_ingredients(), normalized)
        self.assert_foreign_key_integrity()

    def test_two_ingredients_preserve_positional_association_and_raw_fields(self):
        row = (ROW[0], ROW[1], " METFORMINE / GLIBENCLAMIDE ", " 500 / 2.5 ", " MG / MG ", *ROW[5:])
        self.write_workbook([row])
        self.importer.import_xlsx(self.xlsx_path)
        self.assertEqual(self.read_records(), [row])
        self.assertEqual(self.read_ingredients(), [
            (ROW[0], 1, "METFORMINE", "500", "MG"),
            (ROW[0], 2, "GLIBENCLAMIDE", "2.5", "MG"),
        ])

    def test_missing_strength_or_unit_keeps_ingredients(self):
        for strength, unit in [(None, "MG / MG"), ("0.625 / 2", None), (None, None)]:
            with self.subTest(strength=strength, unit=unit):
                row = (ROW[0], ROW[1], "INDAPAMIDE / PERINDOPRIL", strength, unit, *ROW[5:])
                self.write_workbook([row])
                self.importer.import_xlsx(self.xlsx_path)
                self.assertEqual(self.read_ingredients(), [
                    (ROW[0], 1, "INDAPAMIDE", "0.625" if strength else None, "MG" if unit else None),
                    (ROW[0], 2, "PERINDOPRIL", "2" if strength else None, "MG" if unit else None),
                ])

    def test_observed_single_ingredient_concentration_expressions_are_not_split(self):
        for ingredient, strength, unit in [
            ("AMISULPRIDE", "100", "MG/ML"),
            ("FER", "100 / 5", "MG/ML"),
            ("EPIRUBICINE", "50 / 25", "MG/ML"),
            ("MULTIVITAMINES ET MINERAUX", None, "NA"),
        ]:
            with self.subTest(ingredient=ingredient):
                row = (ROW[0], ROW[1], ingredient, strength, unit, *ROW[5:])
                self.write_workbook([row])
                self.importer.import_xlsx(self.xlsx_path)
                self.assertEqual(self.read_ingredients(), [(ROW[0], 1, ingredient, strength, unit)])

    def test_observed_compound_unit_is_kept_inside_positional_unit_list(self):
        row = (ROW[0], ROW[1], "LIDOCAINE / CETRIMIDE", "15 / 0.15", "% / G/100G", *ROW[5:])
        self.write_workbook([row])
        self.importer.import_xlsx(self.xlsx_path)
        self.assertEqual(self.read_ingredients(), [
            (ROW[0], 1, "LIDOCAINE", "15", "%"),
            (ROW[0], 2, "CETRIMIDE", "0.15", "G/100G"),
        ])

    def test_observed_mismatches_do_not_guess_associations(self):
        for dci, strength, unit, expected in [
            ("CYPROHEPTADINE / VITAMINES", "1.5", "MG / NA",
             [("CYPROHEPTADINE", None, "MG"), ("VITAMINES", None, "NA")]),
            ("HYDROXYLETHYLAMIDON / CHLORURE DE SODIUM", "6", "%",
             [("HYDROXYLETHYLAMIDON", None, None), ("CHLORURE DE SODIUM", None, None)]),
            ("VALERATE D'ESTRADIOL / DIENOGEST", None, "NA",
             [("VALERATE D'ESTRADIOL", None, None), ("DIENOGEST", None, None)]),
            ("ACIDE ASCORBIQUE (VITAMINE C) / PYRIDOXINE (VITAMINE B6) / NICOTINAMIDE (VIT PP)",
             "500", "MG / NA / NA",
             [("ACIDE ASCORBIQUE (VITAMINE C)", None, "MG"),
              ("PYRIDOXINE (VITAMINE B6)", None, "NA"), ("NICOTINAMIDE (VIT PP)", None, "NA")]),
        ]:
            with self.subTest(dci=dci):
                row = (ROW[0], ROW[1], dci, strength, unit, *ROW[5:])
                self.write_workbook([row])
                with self.assertLogs("drug_data_sync.cnops.importer", level="WARNING"):
                    result = self.importer.import_xlsx(self.xlsx_path)
                self.assertEqual(result.skipped_rows, 0)
                self.assertEqual(self.read_records(), [row])
                self.assertEqual(self.read_ingredients(), [
                    (ROW[0], position, *values) for position, values in enumerate(expected, 1)
                ])

    def test_reimport_replaces_obsolete_positions_and_retains_absent_codes(self):
        multi = (ROW[0], ROW[1], "A/B/C", "1/2/3", "MG / MG / MG", *ROW[5:])
        other = ("other-code", *ROW[1:])
        self.write_workbook([multi, other])
        self.importer.import_xlsx(self.xlsx_path)
        self.assertEqual([row[:3] for row in self.read_normalized_ingredients()], [
            (ROW[0], 1, "A"), (ROW[0], 2, "B"), (ROW[0], 3, "C"),
            ("other-code", 1, "SUBSTANCE EXEMPLE"),
        ])
        self.assert_foreign_key_integrity()
        self.write_workbook([ROW])
        self.importer.import_xlsx(self.xlsx_path)
        self.assertEqual(self.read_ingredients(), [
            (ROW[0], 1, ROW[2], "500", "MG"), ("other-code", 1, ROW[2], "500", "MG"),
        ])
        self.assertEqual([row[:3] for row in self.read_normalized_ingredients()], [
            (ROW[0], 1, "SUBSTANCE EXEMPLE"), ("other-code", 1, "SUBSTANCE EXEMPLE"),
        ])
        self.assert_foreign_key_integrity()

    def test_normalized_write_failure_rolls_back_entire_import(self):
        multi = (ROW[0], ROW[1], "PARACÉTAMOL / LIDOCAÏNE", "500/100", "MG / MG/5ML", *ROW[5:])
        other = ("other-code", *ROW[1:])
        self.write_workbook([multi, other])
        self.importer.import_xlsx(self.xlsx_path)
        records = self.read_records()
        ingredients = self.read_ingredients()
        normalized = self.read_normalized_ingredients()
        forms = self.read_normalized_fields()
        self.assert_consistent_projections()
        for operation, target_code in [
            ("INSERT", ROW[0]), ("INSERT", "new-code"), ("DELETE", ROW[0]),
        ]:
            with self.subTest(operation=operation, target_code=target_code):
                # Fail after the first normalized insert, or during child deletion.
                reference = "NEW" if operation == "INSERT" else "OLD"
                with closing(sqlite3.connect(self.database_path)) as connection:
                    connection.execute(
                        f"CREATE TRIGGER fail_normalized_write BEFORE {operation} "
                        "ON cnops_active_ingredients_normalized "
                        f"WHEN {reference}.position = 2 BEGIN "
                        "SELECT RAISE(ABORT, 'controlled normalized write failure'); END"
                    )
                    connection.commit()
                # A completed earlier medicine must also roll back when a later one fails.
                changed_other = (other[0], "Changed earlier medicine", "CAFÉINE",
                                 ROW[3], ROW[4], "COMPRIME LP", "1 FLACON 60 ML", *ROW[7:])
                changed_target = (
                    target_code, "Changed target", "D’ALFUZOSINE / CAFÉINE",
                    "1/2", "MG / MG", "SOLUTION INJECTABLE", "1 TUBE 30 G", *ROW[7:],
                )
                self.write_workbook([changed_other, changed_target])
                with self.assertLogs("drug_data_sync.cnops.importer", level="ERROR"):
                    with self.assertRaisesRegex(
                        sqlite3.IntegrityError, "controlled normalized write failure"
                    ):
                        self.importer.import_xlsx(self.xlsx_path)
                self.assertEqual(self.read_records(), records)
                self.assertEqual(self.read_ingredients(), ingredients)
                self.assertEqual(self.read_normalized_ingredients(), normalized)
                self.assertEqual(self.read_normalized_fields(), forms)
                self.assert_consistent_projections()
                with closing(sqlite3.connect(self.database_path)) as connection:
                    connection.execute("DROP TRIGGER fail_normalized_write")
                    connection.commit()

    def test_missing_dci_on_update_removes_previous_ingredients_only(self):
        self.write_workbook([ROW])
        self.importer.import_xlsx(self.xlsx_path)
        updated = (ROW[0], ROW[1], None, *ROW[3:])
        self.write_workbook([updated])
        with self.assertLogs("drug_data_sync.cnops.importer", level="WARNING"):
            result = self.importer.import_xlsx(self.xlsx_path)
        self.assertEqual(result.imported_rows, 1)
        self.assertEqual(self.read_records(), [updated])
        self.assertEqual(self.read_ingredients(), [])

    def test_empty_positional_values_remain_null_without_shifting(self):
        row = (ROW[0], ROW[1], "A / B / C", "1 / / 3", "MG / MG / MG", *ROW[5:])
        self.write_workbook([row])
        self.importer.import_xlsx(self.xlsx_path)
        self.assertEqual(self.read_ingredients(), [
            (ROW[0], 1, "A", "1", "MG"),
            (ROW[0], 2, "B", None, "MG"),
            (ROW[0], 3, "C", "3", "MG"),
        ])

    def test_ambiguous_compact_unit_list_is_not_assigned(self):
        row = (ROW[0], ROW[1], "A / B", "1 / 2", "MG/ML", *ROW[5:])
        self.write_workbook([row])
        with self.assertLogs("drug_data_sync.cnops.importer", level="WARNING"):
            self.importer.import_xlsx(self.xlsx_path)
        self.assertEqual(self.read_ingredients(), [
            (ROW[0], 1, "A", "1", None), (ROW[0], 2, "B", "2", None),
        ])

    def test_child_insert_failure_rolls_back_parent_and_child_changes(self):
        self.write_workbook([ROW])
        self.importer.import_xlsx(self.xlsx_path)
        before = self.read_ingredients()
        with closing(sqlite3.connect(self.database_path)) as connection:
            connection.execute(
                "CREATE TRIGGER fail_second_ingredient BEFORE INSERT ON cnops_active_ingredients "
                "WHEN NEW.position = 2 BEGIN SELECT RAISE(ABORT, 'child insert failure'); END"
            )
            connection.commit()
        multi = (ROW[0], "Changed name", "A / B", "1 / 2", "MG / MG", *ROW[5:])
        self.write_workbook([multi])
        with self.assertLogs("drug_data_sync.cnops.importer", level="ERROR"):
            with self.assertRaises(sqlite3.IntegrityError):
                self.importer.import_xlsx(self.xlsx_path)
        self.assertEqual(self.read_records(), [ROW])
        self.assertEqual(self.read_ingredients(), before)

    def test_upsert_updates_fields_without_deleting_absent_codes(self):
        other = ("other-code", *ROW[1:])
        self.write_workbook([ROW, other])
        self.importer.import_xlsx(self.xlsx_path)
        updated = (ROW[0], "Nouveau nom", *ROW[2:7], 30, *ROW[8:])
        self.write_workbook([updated])
        self.importer.import_xlsx(self.xlsx_path)
        self.assertEqual(self.read_records(), [updated, other])

    def test_distinct_codes_can_describe_identical_products(self):
        other = ("other-code", *ROW[1:])
        self.write_workbook([ROW, other])
        self.importer.import_xlsx(self.xlsx_path)
        self.assertEqual(self.read_records(), [ROW, other])

    def test_skips_invalid_rows_and_reports_worksheet_row_numbers(self):
        invalid_rows = [
            (None, *ROW[1:]),
            ("  ", *ROW[1:]),
            (12.5, *ROW[1:]),
            (True, *ROW[1:]),
            ("=1+1", *ROW[1:]),
            ("date-code", datetime(2026, 1, 1), *ROW[2:]),
        ]
        self.write_workbook([*invalid_rows, (None,) * len(HEADERS), ROW])
        result = self.importer.import_xlsx(self.xlsx_path)
        self.assertEqual(result.imported_rows, 1)
        self.assertEqual(result.skipped_rows, len(invalid_rows))
        self.assertEqual(len(result.errors), len(invalid_rows))
        for row_number, message in enumerate(result.errors, start=2):
            self.assertTrue(message.startswith(f"Row {row_number}:"), message)
        self.assertEqual(self.read_records(), [ROW])

    def test_accepts_reordered_columns(self):
        self.write_workbook([tuple(reversed(ROW))], tuple(reversed(HEADERS)))
        self.importer.import_xlsx(self.xlsx_path)
        self.assertEqual(self.read_records(), [ROW])

    def test_update_replaces_previous_value_with_null(self):
        self.write_workbook([ROW])
        self.importer.import_xlsx(self.xlsx_path)
        updated = (*ROW[:7], None, *ROW[8:])
        self.write_workbook([updated])
        self.importer.import_xlsx(self.xlsx_path)
        self.assertEqual(self.read_records(), [updated])

    def test_duplicate_code_uses_last_valid_row(self):
        updated = (ROW[0], "Dernier nom", *ROW[2:])
        self.write_workbook([ROW, updated])
        result = self.importer.import_xlsx(self.xlsx_path)
        self.assertEqual(result.imported_rows, 2)
        self.assertEqual(self.read_records(), [updated])

    def test_logs_skipped_rows_and_successful_commit(self):
        self.write_workbook([(None, *ROW[1:]), ROW])
        with self.assertLogs("drug_data_sync.cnops.importer", level="DEBUG") as logs:
            result = self.importer.import_xlsx(self.xlsx_path)
        self.assertEqual(result.imported_rows, 1)
        self.assertTrue(any(
            record.levelname == "WARNING" and "row 2" in record.getMessage()
            for record in logs.records
        ))
        self.assertTrue(any(
            record.levelname == "DEBUG" and "CODE=001234" in record.getMessage()
            for record in logs.records
        ))
        self.assertTrue(any(
            "committed: imported=1 skipped=1" in record.getMessage()
            for record in logs.records
        ))

    def test_logs_workbook_open_failure_and_preserves_exception(self):
        with self.assertLogs("drug_data_sync.cnops.importer", level="ERROR") as logs:
            with self.assertRaises(FileNotFoundError):
                self.importer.import_xlsx(self.xlsx_path)
        self.assertIsNotNone(logs.records[0].exc_info)

    def test_database_error_rolls_back_valid_rows(self):
        self.write_workbook([ROW])
        self.importer.import_xlsx(self.xlsx_path)
        with closing(sqlite3.connect(self.database_path)) as connection:
            connection.execute(
                "CREATE TRIGGER reject_blocked_code BEFORE INSERT ON cnops_drugs "
                "WHEN NEW.CODE = 'blocked' BEGIN "
                "SELECT RAISE(ABORT, 'simulated database error'); END"
            )
            connection.commit()
        updated = (ROW[0], "Changed name", *ROW[2:])
        self.write_workbook([updated, ("blocked", *ROW[1:])])
        with self.assertLogs("drug_data_sync.cnops.importer", level="INFO") as logs:
            with self.assertRaises(sqlite3.IntegrityError):
                self.importer.import_xlsx(self.xlsx_path)
        self.assertTrue(any(record.exc_info for record in logs.records))
        self.assertFalse(any("import committed" in record.getMessage() for record in logs.records))
        self.assertEqual(self.read_records(), [ROW])

    def test_imports_actual_cnops_file_when_available(self):
        source = Path(__file__).resolve().parents[1] / "raw_data/cnops/ref-des-medicaments-cnops-2014.xlsx"
        if not source.exists():
            self.skipTest("The original CNOPS workbook is not available")
        result = self.importer.import_xlsx(source)
        self.assertEqual(result.imported_rows, 5917)
        self.assertEqual(result.skipped_rows, 0, result.errors)
        self.assertEqual(len(self.read_records()), 5917)
        ingredients = self.read_ingredients()
        self.assertEqual(len(ingredients), 6749)
        self.assertEqual(len({row[0] for row in ingredients}), 5917)
        normalized = self.read_normalized_ingredients()
        self.assertEqual(len(normalized), 6749)
        self.assertEqual(Counter(row[-1] for row in normalized), {
            "PARSED": 6519, "MISSING": 216, "UNRESOLVED": 14,
        })
        self.assertIn(
            ("6118010116230", 1, "OXALIPLATINE", "200", "MG", None, None, "PARSED"), normalized,
        )
        self.assertIn(
            ("6118001210152", 1, "FER", "100", "MG", "5", "ML", "PARSED"), normalized,
        )
        presentations = self.read_presentations()
        self.assertEqual(len(presentations), 5917)
        self.assertEqual(Counter(row[-1] for row in presentations), {"PARSED": 5484, "UNRESOLVED": 433})
        derived = self.read_derivations()
        self.assertEqual(Counter(row[6] for row in derived), {"DERIVED": 4, "UNRESOLVED": 6745})
        self.assertEqual([row[0] for row in derived if row[6] == "DERIVED"],
                         ["6118001081646", "6118001230235", "6118001230242", "6118010116230"])
        self.assert_consistent_projections()
        self.importer.import_xlsx(source)
        self.assertEqual(len(self.read_records()), 5917)
        self.assertEqual(self.read_ingredients(), ingredients)
        self.assertEqual(self.read_normalized_ingredients(), normalized)
        self.assertEqual(self.read_presentations(), presentations)
        self.assertEqual(self.read_derivations(), derived)
        self.assert_consistent_projections()

    def test_derived_reimport_clears_stale_values_and_is_idempotent(self):
        original = list(ROW)
        original[2:7] = ["OXALIPLATINE", "200", "MG", "SOLUTION A DILUER POUR PERFUSION", "1 BOITE 1 FLACON 40 ML"]
        changes = [{}, {6: "1 FLACON 41 ML"}, {5: "POUDRE POUR SOLUTION POUR PERFUSION"},
                   {3: None}, {6: None}, {4: "MG/ML"}, {2: "OXALIPLATINE/A"}, {}, {2: None}]
        for changeset in changes:
            with self.subTest(changes=changeset):
                row = original.copy()
                for index, value in changeset.items():
                    row[index] = value
                self.write_workbook([row])
                self.importer.import_xlsx(self.xlsx_path)
                first = self.read_derivations()
                self.assert_consistent_projections()
                if not changeset:
                    self.assertEqual(first[0][2:6], ("5", "MG", "1", "ML"))
                elif row[2] is None:
                    self.assertEqual(first, [])
                else:
                    self.assertTrue(all(result[2:6] == (None,) * 4 for result in first))
                self.importer.import_xlsx(self.xlsx_path)
                self.assertEqual(first, self.read_derivations())
                self.assert_consistent_projections()

    def test_derived_failure_rolls_back_all_tables(self):
        positive = list(ROW)
        positive[2:7] = ["OXALIPLATINE", "200", "MG", "SOLUTION A DILUER POUR PERFUSION", "1 FLACON 40 ML"]
        self.write_workbook([positive])
        self.importer.import_xlsx(self.xlsx_path)
        readers = [self.read_records, self.read_ingredients, self.read_normalized_ingredients,
                   self.read_normalized_fields, self.read_presentations, self.read_derivations]
        before = [read() for read in readers]
        with closing(sqlite3.connect(self.database_path)) as connection:
            connection.execute("CREATE TRIGGER fail_derivation BEFORE INSERT ON cnops_active_ingredients_derived "
                               "WHEN NEW.cnops_code = '001234' BEGIN SELECT RAISE(ABORT, 'controlled failure'); END")
            connection.commit()
        positive[6] = "1 FLACON 41 ML"
        self.write_workbook([("new", *ROW[1:]), positive])
        with self.assertRaises(sqlite3.IntegrityError):
            self.importer.import_xlsx(self.xlsx_path)
        self.assertEqual(before, [read() for read in readers])
        self.assert_consistent_projections()

    def test_derived_table_upgrade_preserves_projections_until_reimport(self):
        self.write_workbook([ROW])
        self.importer.import_xlsx(self.xlsx_path)
        before = (self.read_records(), self.read_normalized_ingredients(), self.read_presentations())
        with closing(sqlite3.connect(self.database_path)) as connection:
            connection.execute("DROP TABLE cnops_active_ingredients_derived")
            self.importer._create_table(connection)
            self.importer._create_table(connection)
            connection.commit()
        self.assertEqual(self.read_derivations(), [])
        self.assertEqual(before, (self.read_records(), self.read_normalized_ingredients(), self.read_presentations()))
        self.importer.import_xlsx(self.xlsx_path)
        self.assert_consistent_projections()

    def test_derived_schema_enforces_composite_keys_and_status(self):
        self.write_workbook([ROW])
        self.importer.import_xlsx(self.xlsx_path)
        with closing(sqlite3.connect(self.database_path)) as connection:
            connection.execute("PRAGMA foreign_keys = ON")
            columns = connection.execute("PRAGMA table_info(cnops_active_ingredients_derived)").fetchall()
            self.assertEqual([row[1] for row in columns], ["cnops_code", "position", *ConcentrationResult._fields])
            self.assertEqual([row[5] for row in columns], [1, 2, 0, 0, 0, 0, 0, 0, 0])
            keys = connection.execute("PRAGMA foreign_key_list(cnops_active_ingredients_derived)").fetchall()
            self.assertEqual([row[2:5] for row in keys], [
                ("cnops_active_ingredients_normalized", "cnops_code", "cnops_code"),
                ("cnops_active_ingredients_normalized", "position", "position")])
            for code, position in [(ROW[0], 1), (ROW[0], 2), ("missing", 1)]:
                with self.assertRaises(sqlite3.IntegrityError):
                    connection.execute("INSERT INTO cnops_active_ingredients_derived VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                                       (code, position, *ConcentrationResult()))
            for assignment in ["derivation_status = 'INVALID'", "concentration_value = '5'",
                               "derivation_status = 'DERIVED'"]:
                with self.assertRaises(sqlite3.IntegrityError):
                    connection.execute("UPDATE cnops_active_ingredients_derived SET " + assignment)
        self.assert_foreign_key_integrity()

    def test_rejects_invalid_workbook_structure(self):
        cases = (
            (HEADERS, "Wrong sheet"),
            (HEADERS[:-1], "Réf. des médicaments"),
            ((*HEADERS[:-1], "CODE"), "Réf. des médicaments"),
            ((), "Réf. des médicaments"),
        )
        for headers, sheet_name in cases:
            with self.subTest(headers=headers, sheet_name=sheet_name):
                self.write_workbook([], headers, sheet_name)
                with self.assertRaises(ValueError):
                    self.importer.import_xlsx(self.xlsx_path)
                self.assertFalse(self.database_path.exists())


if __name__ == "__main__":
    unittest.main()
