import unittest

from drug_data_sync.cnops.presentation import PresentationResult, parse_presentation


class PresentationParsingTests(unittest.TestCase):
    def test_box_with_counted_contents(self):
        for count, label in [(30, "COMPRIME"), (20, "GELULE"), (12, "CAPSULE MOLLE"),
                             (16, "SACHET"), (30, "COMPRIME PELLICULE SECABLE")]:
            with self.subTest(label=label):
                self.assertEqual(parse_presentation(f"1 BOITE {count} {label}"), PresentationResult(
                    presentation_box_count=1, presentation_content_type=label,
                    presentation_content_count=count, presentation_status="PARSED",
                ))

    def test_box_with_vials_or_syringes_does_not_invent_contents(self):
        for count, label in [(1, "FLACON"), (10, "FLACON"), (2, "SERINGUE PREREMPLIE")]:
            with self.subTest(count=count, label=label):
                self.assertEqual(parse_presentation(f"1 BOITE {count} {label}"),
                                 PresentationResult(1, label, count, presentation_status="PARSED"))

    def test_one_container_with_labelled_volume(self):
        for raw, box, label, amount, unit in [
            ("1 FLACON 60 ML", None, "FLACON", "60", "ML"),
            ("1 BOITE 1 FLACON 40 ML", 1, "FLACON", "40", "ML"),
            ("1 SERINGUE .5 ML", None, "SERINGUE", "0.5", "ML"),
            ("1 SERINGUE PREREMPLIE .5 ML", None, "SERINGUE PREREMPLIE", "0.5", "ML"),
            ("1 POCHE 2 L", None, "POCHE", "2", "L"),
            (" 1 flacon  2.50 ml ", None, "FLACON", "2.5", "ML"),
        ]:
            with self.subTest(raw=raw):
                self.assertEqual(parse_presentation(raw), PresentationResult(
                    box, label, 1, presentation_volume_value=amount,
                    presentation_volume_unit=unit, presentation_status="PARSED",
                ))

    def test_one_container_with_mass_or_counted_contents(self):
        self.assertEqual(parse_presentation("1 TUBE 30 G"), PresentationResult(
            None, "TUBE", 1, presentation_mass_value="30", presentation_mass_unit="G",
            presentation_status="PARSED",
        ))
        self.assertEqual(parse_presentation("1 FLACON 30 GELULE"),
                         PresentationResult(None, "FLACON", 1, "GELULE", 30, presentation_status="PARSED"))

    def test_multiple_containers_with_measurements_are_unresolved(self):
        for raw in ["5 AMPOULE 5 ML", "1 BOITE 10 FLACON 5 ML", "2 FLACON 30 GELULE",
                    "1 FLACON 20 ML 1 SERINGUE PREREMPLIE 10 ML", "1 FLACON 20 ML 10 G"]:
            with self.subTest(raw=raw):
                self.assertEqual(parse_presentation(raw), PresentationResult())

    def test_solvent_kits_and_extra_components_are_unresolved(self):
        for raw in ["1 BOITE 1 FLACON + AMPOULE",
                    "1 BOITE 1 FLACON DE POUDRE+AMPOULE DE SOLVANT",
                    "1 BOITE 1 FLACON DE POUDRE + FLACON DE SOLVANT",
                    "1 COFFRET 1 FLACON 30 ML + 4 COMPRIMES",
                    "1 BOITE 4 1 COMPRIME ET 6 SACHETS"]:
            with self.subTest(raw=raw):
                self.assertEqual(parse_presentation(raw), PresentationResult())

    def test_missing_input(self):
        for raw in [None, "", " \t\n "]:
            with self.subTest(raw=raw):
                self.assertEqual(parse_presentation(raw), PresentationResult(presentation_status="MISSING"))

    def test_unsupported_or_ambiguous_input(self):
        for raw in ["NA", "40 ML", "BOITE DE 16", "2 BOITE 30 COMPRIME", "1 FLACON 0 ML",
                    "1 FLACON -5 ML", "1 FLACON 20 MG/ML", "1 FLACON 120 DOSE",
                    "1 FLACON 5 ML EXTRA", "1 FLACON 2,5 ML", "0 FLACON 20 ML", "1 BOITE 0 COMPRIME",
                    "1 BOITE 99999999999999999999999 COMPRIME"]:
            with self.subTest(raw=raw):
                self.assertEqual(parse_presentation(raw), PresentationResult())


if __name__ == "__main__":
    unittest.main()
