import unittest

from drug_data_sync.cnops.normalization import (
    FORM_ALIASES,
    comparison_key,
    normalize_pharmaceutical_form,
)


class ComparisonKeyTests(unittest.TestCase):
    def test_removes_diacritics_and_uppercases(self):
        for value in ["PARACÉTAMOL", "paracétamol", "PARACE\u0301TAMOL"]:
            with self.subTest(value=value):
                self.assertEqual(comparison_key(value), "PARACETAMOL")

    def test_strips_surrounding_whitespace(self):
        self.assertEqual(comparison_key("  PARACÉTAMOL  "), "PARACETAMOL")

    def test_collapses_consecutive_whitespace(self):
        self.assertEqual(
            comparison_key("CHLORHYDRATE   DE   LIDOCAÏNE"),
            "CHLORHYDRATE DE LIDOCAINE",
        )

    def test_normalizes_typographic_apostrophe(self):
        self.assertEqual(comparison_key("D’ALFUZOSINE"), "D'ALFUZOSINE")
        self.assertEqual(comparison_key("D'ALFUZOSINE"), "D'ALFUZOSINE")

    def test_combines_all_rules_with_unicode_whitespace(self):
        self.assertEqual(
            comparison_key(" \t chlorhydrate\u00a0\u00a0d’alfuzosine\n hydraté \r\n"),
            "CHLORHYDRATE D'ALFUZOSINE HYDRATE",
        )

    def test_empty_or_whitespace_only_input_returns_empty_string(self):
        for value in ["", " \t\n\u00a0 "]:
            with self.subTest(value=value):
                self.assertEqual(comparison_key(value), "")

    def test_preserves_pharmaceutical_words_and_other_punctuation(self):
        self.assertEqual(
            comparison_key("chlorhydrate de lidocaïne (monohydraté) / acide-L-ascorbique"),
            "CHLORHYDRATE DE LIDOCAINE (MONOHYDRATE) / ACIDE-L-ASCORBIQUE",
        )
        self.assertEqual(comparison_key("œstradiol"), "ŒSTRADIOL")

    def test_is_idempotent(self):
        value = "  chlorhydrate   d’alfuzosine hydraté  "
        key = comparison_key(value)
        self.assertEqual(comparison_key(key), key)


class PharmaceuticalFormTests(unittest.TestCase):
    def test_baseline_uses_comparison_key(self):
        for value in ["  comprimé  pelliculé sécable ", "GÉLULE\tLP", "solution d’irrigation"]:
            with self.subTest(value=value):
                self.assertEqual(normalize_pharmaceutical_form(value), comparison_key(value))

    def test_missing_and_blank_return_none(self):
        for value in [None, "", " \t\n\u00a0 "]:
            with self.subTest(value=value):
                self.assertIsNone(normalize_pharmaceutical_form(value))

    def test_every_curated_alias(self):
        aliases = {
            "POUDRE POUR SUSPENTION BUVABLE": "POUDRE POUR SUSPENSION BUVABLE",
            "SOLVANT POUR PEPARATION INJECTABLE": "SOLVANT POUR PREPARATION INJECTABLE",
            "SOLUTION POUR LAVAGE OCCULAIRE": "SOLUTION POUR LAVAGE OCULAIRE",
            "COMPRIME SECABLE EFFERVESCENT": "COMPRIME EFFERVESCENT SECABLE",
            "GELULE A LP": "GELULE LP",
        }
        self.assertEqual(FORM_ALIASES, aliases)
        for source, target in aliases.items():
            with self.subTest(source=source):
                self.assertEqual(normalize_pharmaceutical_form(source), target)
                self.assertEqual(normalize_pharmaceutical_form(f"  {source.lower()}  "), target)
                self.assertEqual(normalize_pharmaceutical_form(target), target)

    def test_meaningful_distinctions_are_preserved(self):
        forms = [
            "COMPRIME", "COMPRIME LP", "COMPRIME LM", "COMPRIME OSMOTIQUE LP",
            "COMPRIME GASTRO-RESISTANT", "COMPRIME EFFERVESCENT", "COMPRIME DISPERSIBLE",
            "COMPRIME ORODISPERSIBLE", "COMPRIME SECABLE", "COMPRIME PELLICULE",
            "COMPRIME PELLICULE SECABLE", "SOLUTION INJECTABLE", "SOLUTION POUR PERFUSION",
            "SOLUTION INJECTABLE POUR PERFUSION", "POUDRE POUR SOLUTION INJECTABLE",
            "SUSPENSION INJECTABLE", "SOLUTION INJECTABLE LP", "GELULE LP", "GELULE LM",
        ]
        self.assertEqual([normalize_pharmaceutical_form(form) for form in forms], forms)
        self.assertEqual(len({normalize_pharmaceutical_form(form) for form in forms}), len(forms))
        # No generic word-order rewriting, even for superficially similar labels.
        self.assertEqual(normalize_pharmaceutical_form("SECABLE COMPRIME"), "SECABLE COMPRIME")

    def test_is_idempotent(self):
        for value in [None, "", "  comprimé pelliculé ", *FORM_ALIASES, *FORM_ALIASES.values()]:
            with self.subTest(value=value):
                normalized = normalize_pharmaceutical_form(value)
                self.assertEqual(normalize_pharmaceutical_form(normalized), normalized)


if __name__ == "__main__":
    unittest.main()
