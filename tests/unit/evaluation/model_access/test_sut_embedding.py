import json
import unittest

from template.evaluation.model_access.common_call import CallPolicy, HttpResponse, ModelCallError
from template.evaluation.model_access.sut_embedding import ObservedTransport, OpenAIEmbeddingSeam
from template.evaluation.scripts.canonical_job_worker import _usage_from_sut_observations


class Responses:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.payloads = []

    def post_json(self, url, *, headers, payload, timeout):
        self.payloads.append(payload)
        return next(self.responses)


class NativeEmbeddingTests(unittest.TestCase):
    def seam(self, responses):
        rows = []
        transport = Responses(responses)
        seam = OpenAIEmbeddingSeam(model="BAAI/bge-m3", dimensions=2, endpoint="http://local/v1", token="local-token",
                                  observe=lambda **row: rows.append(row), policy=CallPolicy(2, 2, 1, backoff_seconds=(0,)), transport=transport)
        return seam, rows, transport

    def test_retry_counts_only_real_attempts_and_missing_usage_is_not_zero(self):
        seam, rows, transport = self.seam([
            HttpResponse(503, {}, b'{"error":{"message":"transient"}}'),
            HttpResponse(200, {"X-Mem2-Cache-Status": "hit"}, json.dumps({"data": [{"index": 0, "embedding": [1, 2]}], "usage": {"prompt_tokens": 7, "completion_tokens": 0, "total_tokens": 7}}).encode()),
        ])
        self.assertEqual(seam.embed(["unchanged"]), [[1, 2]])
        self.assertEqual(len(transport.payloads), 2)
        self.assertTrue(all(payload == {"model": "BAAI/bge-m3", "input": ["unchanged"]} for payload in transport.payloads))
        usage = _usage_from_sut_observations(rows)["embedding"]
        self.assertEqual(usage["upstream"]["missing_usage"], 1)
        self.assertEqual(usage["cache"]["total_tokens"], 7)
        self.assertEqual(usage["cache"]["retries"], 1)
        self.assertEqual(rows[0]["metadata"]["logical_request_id"], rows[1]["metadata"]["logical_request_id"])

    def test_dimension_validation_preserves_provider_usage_on_failure(self):
        seam, rows, _ = self.seam([HttpResponse(200, {}, json.dumps({"data": [{"index": 0, "embedding": [1]}], "usage": {"prompt_tokens": 9, "completion_tokens": 0, "total_tokens": 9}}).encode())])
        with self.assertRaises(ModelCallError):
            seam.embed(["text"])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["usage"]["total_tokens"], 9)
        self.assertEqual(rows[0]["state"], "failed")

    def test_non_object_json_still_records_the_failed_provider_attempt(self):
        rows = []
        response = HttpResponse(200, {}, b'[]')
        transport = ObservedTransport(lambda **row: rows.append(row), Responses([response]), dimensions=2)
        self.assertIs(transport.post_json("http://local/v1/embeddings", headers={},
                                         payload={"model": "BAAI/bge-m3", "input": ["text"]}, timeout=1), response)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["state"], "failed")
        self.assertEqual(rows[0]["usage_status"], "missing")
        self.assertEqual(rows[0]["metadata"]["http_status"], 200)


if __name__ == "__main__":
    unittest.main()
