from opentelemetry.trace import Tracer

from telemetry.telemetry_setup import provider


_tracer = provider.get_tracer("input_prompt_parsing")


def get_input_prompt_parsing_tracer() -> Tracer:
    return _tracer
