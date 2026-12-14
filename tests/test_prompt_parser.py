import json
import unittest

from pydantic import ValidationError

from prompt_parsing.validation import EmptyQuery, ParsedQuery, validate_parsed_query


class QueryValidationTests(unittest.TestCase):
    def test_valid_extraction_preserves_wording(self):
        payload = {
            "drugs": [{"name": "Doliprane", "dosage": "500 mg"}],
            "intents": ["posology_and_administration", "adverse_effects"],
            "patient_context": ["insuffisance rénale"],
        }
        result = validate_parsed_query(json.dumps(payload))
        self.assertIsInstance(result, ParsedQuery)
        self.assertEqual(result.model_dump(), payload)

    def test_empty_object_is_supported(self):
        result = validate_parsed_query("{}")
        self.assertIsInstance(result, EmptyQuery)
        self.assertEqual(result.model_dump(), {})

    def test_empty_optional_information(self):
        payload = {
            "drugs": [{"name": "Doliprane", "dosage": ""}],
            "intents": [],
            "patient_context": [],
        }
        self.assertEqual(
            validate_parsed_query(json.dumps(payload)).model_dump(), payload
        )

    def test_invalid_contracts_are_rejected(self):
        valid = {
            "drugs": [{"name": "Doliprane", "dosage": ""}],
            "intents": [],
            "patient_context": [],
        }
        invalid_payloads = {
            "unknown intent": {**valid, "intents": ["unknown"]},
            "duplicate intent": {**valid, "intents": ["interactions", "interactions"]},
            "null context": {**valid, "patient_context": None},
            "blank context": {**valid, "patient_context": [" "]},
            "wrong intent type": {**valid, "intents": "interactions"},
            "missing field": {"drugs": valid["drugs"], "intents": []},
            "extra field": {**valid, "answer": "unexpected"},
            "no named drug": {**valid, "drugs": []},
            "blank name": {**valid, "drugs": [{"name": " ", "dosage": ""}]},
            "numeric dosage": {**valid, "drugs": [{"name": "X", "dosage": 500}]},
            "missing dosage": {**valid, "drugs": [{"name": "X"}]},
            "extra drug field": {
                **valid, "drugs": [{"name": "X", "dosage": "", "form": "tablet"}]
            },
            "array response": [],
            "null response": None,
        }
        for label, payload in invalid_payloads.items():
            with self.subTest(label=label):
                with self.assertRaises(ValidationError):
                    validate_parsed_query(json.dumps(payload))

    def test_malformed_or_wrapped_json_is_rejected(self):
        for response in ('{"drugs":', '```json\n{}\n```', '{} trailing text', ''):
            with self.subTest(response=response):
                with self.assertRaises(ValidationError):
                    validate_parsed_query(response)


if __name__ == "__main__":
    unittest.main()
