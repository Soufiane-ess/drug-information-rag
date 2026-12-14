import unittest

from drug_data_sync.cnops.derivation import RULE_ID, derive_concentration
from drug_data_sync.cnops.presentation import parse_presentation
from drug_data_sync.cnops.strength import parse_strength


FORM = "SOLUTION A DILUER POUR PERFUSION"


class ConcentrationDerivationTests(unittest.TestCase):
    def derive(self, ingredient="OXALIPLATINE", amount="200", unit="MG", form=FORM,
               presentation="1 BOITE 1 FLACON 40 ML", count=1):
        return derive_concentration(ingredient, parse_strength(amount, unit), form,
                                    parse_presentation(presentation), count)

    def test_reviewed_pairs_derive_exact_as_supplied_concentration(self):
        for amount, volume in [("50", "10"), ("100", "20"), ("200", "40")]:
            for box in ["", "1 BOITE "]:
                with self.subTest(amount=amount, box=box):
                    result = self.derive(amount=amount, presentation=f"{box}1 FLACON {volume} ML")
                    self.assertEqual(result[:5], ("5", "MG", "1", "ML", "DERIVED"))
                    self.assertEqual(result.derivation_rule, RULE_ID)

    def test_unsafe_or_unreviewed_cases_have_no_derived_value(self):
        cases = [
            ({"form": "POUDRE POUR SOLUTION POUR PERFUSION"}, "UNSUPPORTED_FORM"),
            ({"form": "POUDRE ET SOLVANT POUR SOLUTION INJECTABLE"}, "UNSUPPORTED_FORM"),
            ({"form": None}, "UNSUPPORTED_FORM"),
            ({"ingredient": "DOXORUBICINE", "amount": "1.87", "presentation": "1 FLACON 10 ML"}, "UNREVIEWED_STRENGTH_BASIS"),
            ({"ingredient": "NATALIZUMAB", "amount": "20", "presentation": "1 FLACON 15 ML"}, "UNREVIEWED_STRENGTH_BASIS"),
            ({"presentation": "1 FLACON 50 ML"}, "UNREVIEWED_STRENGTH_BASIS"),
            ({"amount": None}, "STRENGTH_NOT_PARSED"),
            ({"amount": "?"}, "STRENGTH_NOT_PARSED"),
            ({"unit": "MG/ML"}, "ALREADY_HAS_STRENGTH_BASIS"),
            ({"unit": "G"}, "UNSUPPORTED_UNITS"),
            ({"presentation": "1 FLACON 40 L"}, "UNSUPPORTED_UNITS"),
            ({"presentation": None}, "PRESENTATION_NOT_PARSED"),
            ({"presentation": "1 FLACON 20 ML 1 SERINGUE PREREMPLIE 10 ML"}, "PRESENTATION_NOT_PARSED"),
            ({"presentation": "1 FLACON 40 ML + SOLVANT"}, "PRESENTATION_NOT_PARSED"),
            ({"presentation": "2 FLACON 40 ML"}, "PRESENTATION_NOT_PARSED"),
            ({"presentation": "1 SERINGUE 40 ML"}, "SINGLE_VIAL_VOLUME_NOT_ESTABLISHED"),
            ({"presentation": "1 FLACON"}, "SINGLE_VIAL_VOLUME_NOT_ESTABLISHED"),
            ({"presentation": "1 FLACON 40 G"}, "SINGLE_VIAL_VOLUME_NOT_ESTABLISHED"),
            ({"count": 2}, "MULTIPLE_INGREDIENTS"),
        ]
        for arguments, reason in cases:
            with self.subTest(arguments=arguments):
                result = self.derive(**arguments)
                self.assertEqual(result[:4], (None,) * 4)
                self.assertEqual(result.derivation_status, "UNRESOLVED")
                self.assertEqual(result.derivation_reason, reason)
                self.assertIsNone(result.derivation_rule)

    def test_metalyse_remains_unresolved(self):
        result = self.derive(ingredient="TENECTEPLASE", amount="50",
                             form="POUDRE ET SOLVANT POUR SOLUTION INJECTABLE",
                             presentation="1 FLACON 20 ML 1 SERINGUE PREREMPLIE 10 ML")
        self.assertEqual(result.derivation_status, "UNRESOLVED")
        self.assertEqual(result[:4], (None,) * 4)
