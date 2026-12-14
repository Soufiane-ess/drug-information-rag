"""A reviewed, bounded rule for oxaliplatin concentration as supplied."""

from decimal import Decimal
from typing import Literal, NamedTuple

from drug_data_sync.cnops.presentation import PresentationResult
from drug_data_sync.cnops.strength import StrengthResult


RULE_ID = "OXALIPLATIN_SUPPLIED_SOLUTION_V1"
REVIEWED_AMOUNT_VOLUME_PAIRS = frozenset({("50", "10"), ("100", "20"), ("200", "40")})


class ConcentrationResult(NamedTuple):
    concentration_value: str | None = None
    concentration_unit: str | None = None
    concentration_basis_value: str | None = None
    concentration_basis_unit: str | None = None
    derivation_status: Literal["DERIVED", "UNRESOLVED"] = "UNRESOLVED"
    derivation_reason: str = "UNREVIEWED_STRENGTH_BASIS"
    derivation_rule: str | None = None


def derive_concentration(
    ingredient_norm: str,
    strength: StrengthResult,
    form_norm: str | None,
    presentation: PresentationResult,
    ingredient_count: int,
) -> ConcentrationResult:
    """Derive only the reviewed as-supplied cases; never use NOM or raw fields."""
    if (
        strength.strength_status != "PARSED"
        or strength.strength_value is None
        or strength.strength_unit is None
    ):
        return ConcentrationResult(derivation_reason="STRENGTH_NOT_PARSED")
    if strength.strength_basis_value is not None or strength.strength_basis_unit is not None:
        return ConcentrationResult(derivation_reason="ALREADY_HAS_STRENGTH_BASIS")
    if form_norm != "SOLUTION A DILUER POUR PERFUSION":
        return ConcentrationResult(derivation_reason="UNSUPPORTED_FORM")
    if presentation.presentation_status != "PARSED":
        return ConcentrationResult(derivation_reason="PRESENTATION_NOT_PARSED")
    if (
        presentation.presentation_container_type != "FLACON"
        or presentation.presentation_container_count != 1
        or presentation.presentation_box_count not in (None, 1)
        or presentation.presentation_content_type is not None
        or presentation.presentation_content_count is not None
        or presentation.presentation_mass_value is not None
        or presentation.presentation_mass_unit is not None
        or presentation.presentation_volume_value is None
    ):
        return ConcentrationResult(derivation_reason="SINGLE_VIAL_VOLUME_NOT_ESTABLISHED")
    if strength.strength_unit != "MG" or presentation.presentation_volume_unit != "ML":
        return ConcentrationResult(derivation_reason="UNSUPPORTED_UNITS")
    if ingredient_count != 1:
        return ConcentrationResult(derivation_reason="MULTIPLE_INGREDIENTS")
    if ingredient_norm != "OXALIPLATINE" or (
        strength.strength_value, presentation.presentation_volume_value
    ) not in REVIEWED_AMOUNT_VOLUME_PAIRS:
        return ConcentrationResult()

    # All reviewed pairs give an exact terminating decimal; no rounding or conversion.
    value = Decimal(strength.strength_value) / Decimal(presentation.presentation_volume_value)
    canonical = format(value, "f")
    if "." in canonical:
        canonical = canonical.rstrip("0").rstrip(".")
    return ConcentrationResult(
        canonical, "MG", "1", "ML", "DERIVED",
        "REVIEWED_AS_SUPPLIED_AMOUNT_AND_VOLUME", RULE_ID,
    )
