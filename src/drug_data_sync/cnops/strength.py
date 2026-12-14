"""Conservative structural parsing of one extracted CNOPS strength/unit pair."""

import re
from decimal import Decimal
from typing import Literal, NamedTuple


NUMBER = r"[0-9]+(?:[.,][0-9]+)?"
SIMPLE_UNIT = r"(?:[^\W\d_]+(?:(?:[.-]|\s+)[^\W\d_]+)*|%)"


class StrengthResult(NamedTuple):
    strength_value: str | None = None
    strength_unit: str | None = None
    strength_basis_value: str | None = None
    strength_basis_unit: str | None = None
    strength_status: Literal["PARSED", "MISSING", "UNRESOLVED"] = "UNRESOLVED"


def _canonical_decimal(value: str) -> str:
    """Called only for strings matching NUMBER; avoid context-dependent rounding."""
    text = format(Decimal(value.replace(",", ".")), "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def parse_strength(strength: str | None, unit: str | None) -> StrengthResult:
    """Use explicit structure only; unsupported expressions return no values.

    A two-number strength can pair with two bare units (e.g. 100 / 5, MG/ML).
    An additional number inside that unit's denominator is left unresolved.
    """
    if strength is None or not strength.strip():
        return StrengthResult(strength_status="MISSING")
    if unit is None or not unit.strip():
        return StrengthResult()
    strength = strength.strip()
    unit = unit.strip()
    if re.search(r"\bNA\b", unit, flags=re.IGNORECASE):
        return StrengthResult()

    amounts = [part.strip() for part in strength.split("/")]
    if len(amounts) not in (1, 2) or any(not re.fullmatch(NUMBER, part) for part in amounts):
        return StrengthResult()
    units = [part.strip() for part in unit.split("/")]
    if len(units) not in (1, 2) or not re.fullmatch(SIMPLE_UNIT, units[0]):
        return StrengthResult()
    value = _canonical_decimal(amounts[0])
    if len(units) == 1:
        if len(amounts) != 1:
            return StrengthResult()
        return StrengthResult(value, units[0], strength_status="PARSED")

    denominator = re.fullmatch(rf"(?:(?P<value>{NUMBER})\s*)?(?P<unit>{SIMPLE_UNIT})", units[1])
    if denominator is None:
        return StrengthResult()
    basis = denominator.group("value")
    if len(amounts) == 2:
        if basis is not None:
            return StrengthResult()
        basis = amounts[1]
    elif basis is None:
        basis = "1"
    if Decimal(basis.replace(",", ".")) <= 0:
        return StrengthResult()
    return StrengthResult(
        value, units[0], _canonical_decimal(basis), denominator.group("unit"), "PARSED"
    )
