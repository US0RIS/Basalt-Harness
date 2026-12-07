"""Compatibility fallback must never conceal unrelated backend errors."""
import io
import json
import threading
import unittest
from unittest.mock import patch

from harness.adapters import BackendError, OpenAICompatAdapter
from harness.config import Config


SCHEMA = {"type": "object", "properties": {"x": {"type": "integer"}}, "required": ["x"]}


def stream():
    event = {"choices": [{"delta": {"content": '{"x":1}'}, "finish_reason": "stop"}]}
    return io.BytesIO(("data: " + json.dumps(event) + "\n\ndata: [DONE]\n").encode())


class SchemaNegotiation(unittest.TestCase):
    def setUp(self):
        self.ad = OpenAICompatAdapter(Config(backend="openai"))
        self.messages = [{"role": "system", "content": "Preserve this instruction."}, {"role": "user", "content": "Return x"}]

    def test_schema_unsupported_retry_preserves_prompt_and_reports_unenforced(self):
        error = BackendError("http", "HTTP 400: response_format json_schema is not supported")
        with patch("harness.adapters._request", side_effect=[error, stream()]) as req:
            result = self.ad.chat(self.messages, json_schema=SCHEMA)
        self.assertEqual(result.content, '{"x":1}')
        self.assertEqual(req.call_count, 2)
        payload = req.call_args_list[1].args[1]
        self.assertNotIn("response_format", payload)
        self.assertIn("Preserve this instruction.", payload["messages"][0]["content"])
        self.assertIn('"required": ["x"]', payload["messages"][0]["content"])
        self.assertEqual(self.messages[0]["content"], "Preserve this instruction.")
        self.assertFalse(result.native_metrics["structured_output"]["schema_enforced"])

    def test_native_request_never_claims_verified_enforcement(self):
        with patch("harness.adapters._request", return_value=stream()) as req:
            result = self.ad.chat(self.messages, json_schema=SCHEMA)
        self.assertEqual(req.call_count, 1)
        self.assertEqual(result.native_metrics["structured_output"]["mode"], "native_schema_requested")
        self.assertIsNone(result.native_metrics["structured_output"]["schema_enforced"])

    def test_unrelated_errors_do_not_retry(self):
        for error in [BackendError("http", "HTTP 400: invalid json_schema"), BackendError("oom", "response_format unsupported"), BackendError("http", "HTTP 401: unsupported response_format")]:
            with self.subTest(error=error), patch("harness.adapters._request", side_effect=error) as req:
                with self.assertRaises(BackendError):
                    self.ad.chat(self.messages, json_schema=SCHEMA)
                self.assertEqual(req.call_count, 1)

    def test_no_retry_after_cancellation(self):
        cancel = threading.Event()
        cancel.set()
        with patch("harness.adapters._request", side_effect=BackendError("http", "HTTP 422: unsupported response_format")) as req:
            with self.assertRaises(BackendError):
                self.ad.chat(self.messages, json_schema=SCHEMA, cancel=cancel)
            self.assertEqual(req.call_count, 1)
