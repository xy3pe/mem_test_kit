import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from template.evaluation.model_access.common_call import (
    HttpResponse,
    append_audit,
    close_audit_handles,
)


class CommonCallPerfTests(unittest.TestCase):
    def tearDown(self) -> None:
        close_audit_handles()

    def test_http_response_json_payload_skips_roundtrip_and_lazily_encodes_body(self) -> None:
        payload = {"object": "list", "data": [{"index": 0, "embedding": [0.25, 0.75]}]}
        response = HttpResponse(200, {"X-Test": "1"}, json_payload=payload)
        with patch("template.evaluation.model_access.common_call.json.loads") as loads_mock, \
             patch("template.evaluation.model_access.common_call.json.dumps") as dumps_mock:
            self.assertIs(response.json(), payload)
            loads_mock.assert_not_called()
            dumps_mock.assert_not_called()

        # Accessing .body lazily serializes once and matches byte-initialized HttpResponse.
        encoded = response.body
        self.assertEqual(json.loads(encoded), payload)
        byte_resp = HttpResponse(200, {"X-Test": "1"}, encoded)
        self.assertEqual(response, byte_resp)
        self.assertEqual(byte_resp.json(), payload)
        with patch("template.evaluation.model_access.common_call.json.loads") as loads_mock:
            self.assertEqual(byte_resp.json(), payload)
            loads_mock.assert_not_called()

    def test_append_audit_reuses_handle_and_recovers_after_unlink(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            audit_file = Path(directory) / "nested" / "api_audit.jsonl"
            real_open = Path.open
            open_calls = 0

            def counting_open(path_self: Path, *args, **kwargs):
                nonlocal open_calls
                if path_self == audit_file.resolve():
                    open_calls += 1
                return real_open(path_self, *args, **kwargs)

            with patch.object(Path, "open", counting_open):
                for idx in range(5):
                    append_audit({"seq": idx}, audit_file)
            self.assertEqual(open_calls, 1)
            rows = [json.loads(line) for line in audit_file.read_text(encoding="utf-8").splitlines()]
            self.assertEqual([row["seq"] for row in rows], [0, 1, 2, 3, 4])

            # Unlinking the file must trigger transparent reopen without losing writes.
            audit_file.unlink()
            append_audit({"seq": 99}, audit_file)
            reopened = [json.loads(line) for line in audit_file.read_text(encoding="utf-8").splitlines()]
            self.assertEqual([row["seq"] for row in reopened], [99])


if __name__ == "__main__":
    unittest.main()
