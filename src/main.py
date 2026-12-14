from dotenv import load_dotenv
from openrouter.components import ChatMessagesTypedDict
from pydantic import ValidationError
from opentelemetry.trace import Status, StatusCode

from LLMClient.LLMClient import LLMClient
from telemetry.telemetry_setup import shutdown_tracer
from telemetry.input_prompt_parsing_telemetry import get_input_prompt_parsing_tracer
from prompt_parsing.prompt_parser import system_message, delimiter
from prompt_parsing.validation import validate_parsed_query


load_dotenv()
client = LLMClient(model="nvidia/nemotron-3.5-lightning:free")

def run_baseline_scenario():
    messages: list[ChatMessagesTypedDict] = [
        {
            "role": "system",
            "content": """
                You are a helpful medical assistant, in a French medical office.
                Anwer questions about drugs, their side effects, and interactions
                with other drugs, always provinding sources for your answers.*
                If you don't know the answer, say "I don't know" and do not make up an answer.
            """
        },
        {
            "role": "user",
            "content": f"{delimiter}Est ce que Doliprane peut intéragir avec de l'Ibuprofène ?{delimiter}"
        },
    ]

    print(client.generate(messages=messages))

def run_prompt_parsing_scenario():
    user_input_prompt = f"{delimiter}Est ce que la metformine peut être prise par un patient souffrant de diabète de type 2 ?{delimiter}"
    with get_input_prompt_parsing_tracer().start_as_current_span("input_prompt_parsing") as span:
        span.add_event("Starting parsing input prompt")
        messages: list[ChatMessagesTypedDict] = [
            {
                "role": "system",
                "content": system_message
            },
            {
                "role": "user",
                "content": user_input_prompt
            }
        ]
        response = client.generate(messages=messages)
        try:
            parsed_query = validate_parsed_query(str(response))
        except ValidationError as error:
            span.set_status(Status(StatusCode.ERROR, str(error)))
            print("Invalid query-parsing response:")
            print(error)
            return

        response = parsed_query.model_dump_json(indent=2)
        span.set_attribute("parsed_input_prompt", response)
        print(response)
        span.set_status(Status(StatusCode.OK))

def main() -> None:
    run_prompt_parsing_scenario()


if __name__ == "__main__":
    try:
        main()
    finally:
        shutdown_tracer()
