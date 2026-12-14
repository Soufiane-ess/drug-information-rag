from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    TypeAdapter,
    field_validator,
)


Intent = Literal[
    "indications",
    "posology_and_administration",
    "contraindications_and_precautions",
    "interactions",
    "adverse_effects",
    "product_information",
]
NonBlankString = Annotated[str, StringConstraints(pattern=r"\S")]


class Drug(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    name: NonBlankString
    dosage: str


class ParsedQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    drugs: Annotated[list[Drug], Field(min_length=1)]
    intents: list[Intent]
    patient_context: list[NonBlankString]

    @field_validator("intents")
    @classmethod
    def reject_duplicate_intents(cls, intents: list[Intent]) -> list[Intent]:
        if len(intents) != len(set(intents)):
            raise ValueError("Each intent must appear at most once")
        return intents


class EmptyQuery(BaseModel):
    """The empty object requested when no medicine is explicitly named."""

    model_config = ConfigDict(extra="forbid", strict=True)


_query_adapter: TypeAdapter[ParsedQuery | EmptyQuery] = TypeAdapter(
    ParsedQuery | EmptyQuery
)


def validate_parsed_query(response: str) -> ParsedQuery | EmptyQuery:
    """Parse and validate raw LLM JSON; raise ValidationError on invalid output.

    This checks the output contract, not whether extraction matches the query.
    """
    return _query_adapter.validate_json(response)
