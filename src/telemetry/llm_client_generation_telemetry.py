from opentelemetry.trace import Tracer

from telemetry.telemetry_setup import provider


_tracer = provider.get_tracer("llm_client")


def get_generation_tracer() -> Tracer:
    return _tracer
