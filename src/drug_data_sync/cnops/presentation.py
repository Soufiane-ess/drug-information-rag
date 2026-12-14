"""Parse a small, explicit subset of CNOPS presentation labels; never derive doses."""

import re
from decimal import Decimal
from typing import Literal, NamedTuple


# Labels observed among the 641 real presentations. Keep qualifiers verbatim.
CONTAINER_LABELS = (
    "FLACON", "AMPOULE", "AMPOULE INJECTABLE", "AMPOULE BUVABLE",
    "SERINGUE", "SERINGUE PREREMPLIE", "TUBE", "TUBE MONODOSE", "POCHE",
    "FLEXIPOCHE", "BIDON", "POT", "CARTOUCHE", "STYLO", "STYLO PRE-REMPLI",
    "RECIPIENT", "RECIPIENT UNIDOSE",
)
CONTENT_LABELS = (
    "COMPRIME", "COMPRIME PELLICULE", "COMPRIME SECABLE", "COMPRIME PELLICULE SECABLE",
    "COMPRIME ENROBE", "COMPRIME EFFERVESCENT", "COMPRIME GASTRO-RESISTANT",
    "COMPRIME DISPERSIBLE", "COMPRIME ORODISPERSIBLE", "GELULE", "GELULE LP",
    "GELULE GASTRO-RESISTANTE", "CAPSULE", "CAPSULE MOLLE", "SACHET", "SACHET DOSE",
    "SUPPOSITOIRE",
)
COUNT = r"[1-9][0-9]*"
QUANTITY = r"(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)"
CONTENT_PATTERN = re.compile(rf"({COUNT}) ({'|'.join(map(re.escape, CONTENT_LABELS))})")
CONTAINER_PATTERN = re.compile(
    rf"({COUNT}) ({'|'.join(map(re.escape, sorted(CONTAINER_LABELS, key=len, reverse=True)))})"
    r"(?: (.+))?"
)


class PresentationResult(NamedTuple):
    presentation_box_count: int | None = None
    presentation_container_type: str | None = None
    presentation_container_count: int | None = None
    presentation_content_type: str | None = None
    presentation_content_count: int | None = None
    presentation_volume_value: str | None = None
    presentation_volume_unit: str | None = None
    presentation_mass_value: str | None = None
    presentation_mass_unit: str | None = None
    presentation_status: Literal["PARSED", "MISSING", "UNRESOLVED"] = "UNRESOLVED"


def parse_presentation(value: str | None) -> PresentationResult:
    """All-or-nothing grammar; labelled quantities are never usable-dose claims.

    A measurement or content count is retained only for one explicit container.
    Multiple identical containers can be counted when no quantity follows.
    """
    if value is None or not value.strip():
        return PresentationResult(presentation_status="MISSING")
    text = " ".join(value.upper().split())
    box_count = None
    if text.startswith("1 BOITE "):
        box_count = 1
        text = text[len("1 BOITE "):]
    if box_count is not None and (content := CONTENT_PATTERN.fullmatch(text)):
        count = int(content[1])
        if count > 9223372036854775807:
            return PresentationResult()
        return PresentationResult(
            presentation_box_count=box_count, presentation_content_type=content[2],
            presentation_content_count=count, presentation_status="PARSED",
        )
    container = CONTAINER_PATTERN.fullmatch(text)
    if container is None:
        return PresentationResult()
    count, label, tail = int(container[1]), container[2], container[3]
    if count > 9223372036854775807:
        return PresentationResult()
    if tail is None:
        return PresentationResult(box_count, label, count, presentation_status="PARSED")
    if count != 1:
        return PresentationResult()
    if content := CONTENT_PATTERN.fullmatch(tail):
        content_count = int(content[1])
        if content_count > 9223372036854775807:
            return PresentationResult()
        return PresentationResult(box_count, label, count, content[2], content_count,
                                  presentation_status="PARSED")
    measurement = re.fullmatch(rf"({QUANTITY}) (ML|L|G)", tail)
    if measurement is None:
        return PresentationResult()
    quantity = Decimal(measurement[1])
    if quantity <= 0:
        return PresentationResult()
    amount = format(quantity, "f")
    if "." in amount:
        amount = amount.rstrip("0").rstrip(".")
    if measurement[2] in {"ML", "L"}:
        return PresentationResult(box_count, label, count, presentation_volume_value=amount,
                                  presentation_volume_unit=measurement[2], presentation_status="PARSED")
    return PresentationResult(box_count, label, count, presentation_mass_value=amount,
                              presentation_mass_unit="G", presentation_status="PARSED")
