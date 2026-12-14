"""Syntactic name normalization and curated CNOPS form aliases."""

import unicodedata


def comparison_key(value: str) -> str:
    """Normalize whitespace, case, diacritics, and right curly apostrophes only."""
    text = " ".join(value.strip().upper().split())
    text = unicodedata.normalize("NFD", text)
    text = "".join(character for character in text if not unicodedata.combining(character))
    return text.replace("’", "'")


# Exact spelling/wording equivalents reviewed against the 182 CNOPS forms.
FORM_ALIASES = {
    "POUDRE POUR SUSPENTION BUVABLE": "POUDRE POUR SUSPENSION BUVABLE",
    "SOLVANT POUR PEPARATION INJECTABLE": "SOLVANT POUR PREPARATION INJECTABLE",
    "SOLUTION POUR LAVAGE OCCULAIRE": "SOLUTION POUR LAVAGE OCULAIRE",
    "COMPRIME SECABLE EFFERVESCENT": "COMPRIME EFFERVESCENT SECABLE",
    "GELULE A LP": "GELULE LP",
}


def normalize_pharmaceutical_form(value: str | None) -> str | None:
    """Apply comparison_key and exact aliases, retaining all other distinctions."""
    if value is None or not value.strip():
        return None
    key = comparison_key(value)
    return FORM_ALIASES.get(key, key)
