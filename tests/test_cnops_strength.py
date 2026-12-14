import unittest
from decimal import localcontext

from drug_data_sync.cnops.strength import parse_strength


class StrengthParsingTests(unittest.TestCase):
    def test_scalar_amounts_are_canonical_decimal_text(self):
        for source, expected in [
            ("500", "500"), ("2.5", "2.5"), ("0.625", "0.625"),
            ("0,25", "0.25"), ("31.50", "31.5"), ("00500.000", "500"),
            ("0.00", "0"), (" 500 ", "500"),
        ]:
            with self.subTest(source=source):
                self.assertEqual(parse_strength(source, " MG "), (expected, "MG", None, None, "PARSED"))

    def test_decimal_precision_does_not_depend_on_context(self):
        with localcontext() as context:
            context.prec = 3
            self.assertEqual(
                parse_strength("123456789012345678901234567890.123450", "MG"),
                ("123456789012345678901234567890.12345", "MG", None, None, "PARSED"),
            )

    def test_percentages_remain_percentages(self):
        self.assertEqual(parse_strength("0,5", "%"), ("0.5", "%", None, None, "PARSED"))

    def test_explicit_simple_units_are_preserved_without_conversion(self):
        for unit in ["G", "µG", "UI", "MUI", "UI ANTI-XA", "U CEIP",
                     "UNITES ALLERGAN", "UAH", "MMOLE", "MEQ", "U.A.T.EE", "mg"]:
            with self.subTest(unit=unit):
                self.assertEqual(parse_strength("1", unit), ("1", unit, None, None, "PARSED"))
        self.assertEqual(parse_strength("10000", "UI"), ("10000", "UI", None, None, "PARSED"))

    def test_explicit_compound_units_preserve_amount_and_basis(self):
        for strength, unit, expected in [
            ("5", "MG/ML", ("5", "MG", "1", "ML", "PARSED")),
            ("100", "MG/5ML", ("100", "MG", "5", "ML", "PARSED")),
            ("2", "G/100G", ("2", "G", "100", "G", "PARSED")),
            ("8", "MG/1,37 ML", ("8", "MG", "1.37", "ML", "PARSED")),
            ("100", " MG / 2.50 ML ", ("100", "MG", "2.5", "ML", "PARSED")),
            ("1", "G/100ML", ("1", "G", "100", "ML", "PARSED")),
            ("2", "µG/G", ("2", "µG", "1", "G", "PARSED")),
            ("2", "µG/ML", ("2", "µG", "1", "ML", "PARSED")),
            ("2", "µG/H", ("2", "µG", "1", "H", "PARSED")),
            ("2", "G/5ml", ("2", "G", "5", "ml", "PARSED")),
            ("100", "UI / ML", ("100", "UI", "1", "ML", "PARSED")),
        ]:
            with self.subTest(strength=strength, unit=unit):
                self.assertEqual(parse_strength(strength, unit), expected)

    def test_two_strength_numbers_pair_only_with_two_bare_units(self):
        for strength, expected in [
            ("100 / 5", ("100", "MG", "5", "ML", "PARSED")),
            ("50 / 25", ("50", "MG", "25", "ML", "PARSED")),
            ("10 / 5", ("10", "MG", "5", "ML", "PARSED")),
            ("31.50 / 0,25", ("31.5", "MG", "0.25", "ML", "PARSED")),
        ]:
            with self.subTest(strength=strength):
                self.assertEqual(parse_strength(strength, "MG/ML"), expected)

    def test_absent_strength_is_missing_regardless_of_unit(self):
        for strength in [None, "", " \t\n "]:
            for unit in [None, "MG", "NA", "MG/ML"]:
                with self.subTest(strength=strength, unit=unit):
                    self.assertEqual(parse_strength(strength, unit), (None, None, None, None, "MISSING"))

    def test_unsupported_numeric_expressions_are_unresolved(self):
        for strength in ["NA", "NA / 0.25", "35 000", "1.2.3", "1,2.3", "1e3",
                         "NaN", "Infinity", "-5", "+5", ".5", "5.", "5 MG"]:
            with self.subTest(strength=strength):
                self.assertEqual(parse_strength(strength, "MG"), (None, None, None, None, "UNRESOLVED"))

    def test_missing_unknown_or_malformed_units_are_unresolved(self):
        for unit in [None, "", "  ", "NA", "na", "MG/NA", "NA/ML", "MG + G", "5MG", "MG/", "/ML"]:
            with self.subTest(unit=unit):
                self.assertEqual(parse_strength("500", unit), (None, None, None, None, "UNRESOLVED"))

    def test_ambiguous_slashes_and_nonpositive_bases_are_unresolved(self):
        for strength, unit in [
            ("100/5", "MG"), ("1/2/3", "MG/ML"), ("1", "MG/ML/H"),
            ("100/5", "MG/5ML"), ("100/5", "MG/2ML"), ("NA/5", "MG/ML"),
            ("1/0", "MG/ML"), ("1", "MG/0ML"), ("1", "MG/-5ML"),
        ]:
            with self.subTest(strength=strength, unit=unit):
                self.assertEqual(parse_strength(strength, unit), (None, None, None, None, "UNRESOLVED"))


if __name__ == "__main__":
    unittest.main()
