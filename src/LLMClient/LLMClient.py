import os
import json

from openrouter.sdk import OpenRouter
from openrouter.components import ChatMessagesTypedDict
from opentelemetry.trace import Status, StatusCode
from telemetry.llm_client_generation_telemetry import get_generation_tracer


class LLMClient:

    def __init__(self, model: str):
        self.model = model
        self.client = OpenRouter(
            api_key=os.getenv("OPENROUTER_API_KEY")
        )

    def generate(self, messages: list[ChatMessagesTypedDict]):
        with get_generation_tracer().start_as_current_span("llm_generation") as span:
            span.add_event("Starting LLM generation")
            span.set_attribute("model", self.model)
            span.set_attribute("messages", json.dumps(messages))
            response = self.client.chat.send(
                model=self.model,
                messages=messages,
            )
            result = response.choices[0].message.content
            span.set_attribute("result", str(result))
            span.set_status(Status(StatusCode.OK))

        return result
