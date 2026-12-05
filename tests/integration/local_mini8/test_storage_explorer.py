"""Task-scoped Explorer reads over sealed artifacts and mocked backend transports."""

import json
import sys
import unittest
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "template"))
from evaluation.contracts.memory_store import ScopeIdentity
from evaluation.control import console_explorer as explorer
from evaluation.sut.explorer_backends import BackendError, local_url


class ExplorerTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = "f" * 64
        self.folder = self.root / ("a" * 32)
        self.builds = self.folder / "run/artifacts/canonical/history-builds"
        self.builds.mkdir(parents=True)
        self.scope = ScopeIdentity("eval:daily", "", "sample", "", "")
        self.allocation = {
            "schema_version": 1, "memory_store_id": "a" * 64, "run_id": "run-a", "sample_id": 1,
            "sample_attempt": 1, "purpose": "evaluation", "method_fingerprint": "b" * 64,
            "created_at": "2026-12-02", "scope": asdict(self.scope),
            "redis": {"url_identity": "redis://127.0.0.1:6379", "database": 2, "scope_prefix": self.scope.redis_prefix},
            "elasticsearch": {"endpoint_identity": "http://127.0.0.1:9200", "indexes": ["es0", "es1", "es2"]},
            "milvus": {"uri_identity": "http://127.0.0.1:19530", "collections": ["v0", "v1", "v2"]},
        }
        self.unit = {"id": "u1", "scope": asdict(self.scope), "tier": "episodic"}
        self.write_build("run-a")
        (self.folder / "run/mini8-run.json").write_text(json.dumps({"run_id": "run-a"}))

    def write_build(self, run_id):
        data = {"allocation": {**self.allocation, "run_id": run_id}, "history_id": "h", "sample_id": 1,
                "persisted_units": [self.unit, {**self.unit, "id": "other", "scope": {"org": "different"}}]}
        (self.builds / (self.store + ".json")).write_text(json.dumps(data))

    def read(self, op, **body):
        return explorer.task_read(self.folder, self.store, op, body)

    def test_catalog_snapshot_details_and_isolation(self):
        (self.builds / ("0" * 64 + ".json")).write_text('{"sample_id": 2, "history_id": "other"}')
        catalog = explorer.store_catalog(self.folder)
        self.assertEqual(len(catalog), 1)
        self.assertEqual({k: catalog[0][k] for k in ("id", "name", "sample", "unit_count")},
                         {"id": self.store, "name": "h", "sample": 1, "unit_count": 2})
        body = {"scope": asdict(self.scope)}
        listed = self.read("list", **body)
        self.assertEqual(listed["count"], 1)
        self.assertEqual(listed["total_count"], 1)
        self.assertEqual(listed["items"], [self.unit])
        self.assertEqual(listed["tier_counts"], {"": 1, "episodic": 1})
        self.assertEqual(self.read("list", **body, offset=1)["items"], [])
        self.assertEqual(self.read("list", **body, filters={"field": "tier", "op": "eq", "value": "core"})["count"], 0)
        self.assertEqual(self.read("get", **body, unit_id="u1"), self.unit)
        with self.assertRaises(FileNotFoundError):
            self.read("get", **body, unit_id="other")
        with self.assertRaises(ValueError):
            self.read("redis", scope="foreign/scope")
        with self.assertRaises(ValueError):
            self.read("list", scope={})
        with self.assertRaises(FileNotFoundError):
            self.read("delete")
        self.write_build("other-run")
        with self.assertRaises(ValueError):
            self.read("backends")

    def test_scoped_search_and_index_selection(self):
        sent = []

        def handle(request):
            sent.append((request.url.path, json.loads(request.content)))
            return httpx.Response(200, json={"hits": {"total": {"value": 1}, "hits": [
                {"_source": {"logical_id": "chunk", "metadata": {"unit_id": "u1"}, "text": "示例"}, "_score": 2.1}
            ]}})

        def client():
            return httpx.Client(transport=httpx.MockTransport(handle))

        clients = [client(), client()]
        with patch("evaluation.sut.explorer_backends.httpx.Client", side_effect=clients):
            self.read("elasticsearch", layer=0)
            found = self.read("search", query="示例", top_k=3, context={"scope": asdict(self.scope)})
        self.assertEqual([path for path, _ in sent], ["/es0/_search", "/es2/_search"])
        self.assertEqual(sent[1][1]["query"]["bool"]["filter"],
                         [{"term": {"scope." + k: v}} for k, v in asdict(self.scope).items()])
        self.assertEqual(sent[1][1]["size"], 3)
        self.assertEqual(found["items"][0]["unit_id"], "u1")
        self.assertEqual(found["trajectory"][0]["candidate_count"], 1)
        with self.assertRaises(ValueError):
            self.read("elasticsearch", layer=-1)

    def test_milvus_vector_detail_is_json_serializable_and_scoped(self):
        import numpy
        ctor = MagicMock()
        with patch.dict(sys.modules, {"pymilvus": SimpleNamespace(MilvusClient=ctor),
                                      "pymilvus.exceptions": SimpleNamespace(MilvusException=RuntimeError)}):
            client = ctor.return_value
            client.query.return_value = [{"id": "pk", "logical_id": "u1", "vector": [numpy.float32(.5)]}]
            record = self.read("milvus", id="u1", layer=1)
            args, kwargs = client.query.call_args
            self.assertEqual(args, ("v1",))
            self.assertIn('scope_org == "eval:daily"', kwargs["filter"])
            self.assertIn('logical_id == "u1"', kwargs["filter"])
            client.close.assert_called_once()
        self.assertEqual(json.loads(record["text"])["vector"], [.5])

    def test_redis_scans_only_task_namespace_and_database(self):
        prefix = self.scope.redis_prefix + "/memory/"
        connect = MagicMock()
        with patch.dict(sys.modules, {"redis": SimpleNamespace(Redis=SimpleNamespace(from_url=connect)),
                                      "redis.exceptions": SimpleNamespace(RedisError=RuntimeError)}):
            client = connect.return_value.__enter__.return_value
            client.scan_iter.return_value = [(prefix + "u1").encode()]
            self.assertEqual(self.read("redis")["items"], [{"id": "u1"}])
            self.assertEqual(connect.call_args.args, ("redis://127.0.0.1:6379/2",))
            self.assertEqual(client.scan_iter.call_args.kwargs["match"], prefix + "*")
            client.getrange.return_value = b"value"
            self.assertEqual(self.read("redis", id="u1")["text"], "value")
            self.assertEqual(client.getrange.call_args.args[0], prefix + "u1")

    def test_log_pages_are_contiguous_utf8_across_append_and_rotation(self):
        path = self.folder / "execution.log"
        content = "日志" * 15000
        path.write_text(content)
        last = explorer.log_page(self.folder, {})
        first = explorer.log_page(self.folder, {"before": str(last["start"]), "file": last["file_id"]})
        self.assertEqual(first["text"] + last["text"], content)
        with path.open("a") as stream:
            stream.write("续")
        cursor = {"after": str(last["end"]), "file": last["file_id"]}
        self.assertEqual(explorer.log_page(self.folder, cursor)["text"], "续")
        path.rename(self.folder / "previous.log")
        path.write_text("新日志")
        self.assertEqual(explorer.log_page(self.folder, cursor)["text"], "新日志")
        with self.assertRaises(ValueError):
            explorer.log_page(self.folder, {"before": "1", "after": "1"})

    def test_optional_mcp_only_forwards_read_operations_to_configured_origin(self):
        base = "http://127.0.0.1:8080"
        for url in ("http://example.org", base + "/other", "http://user@localhost:1234"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                local_url(url, "http")
        with self.assertRaises(FileNotFoundError):
            explorer.mcp_read(base, "delete", {}, {}, "")
        seen = []
        def respond(req):
            seen.append(req)
            return httpx.Response(200, json={"items": []})
        client = httpx.Client(transport=httpx.MockTransport(respond))
        with patch.object(explorer.httpx, "Client", return_value=client):
            self.assertEqual(explorer.mcp_read(base, "search", {"top_k": 2}, {}, "Bearer fixture")[0], 200)
        self.assertEqual(str(seen[0].url), base + "/explorer/api/search")
        self.assertEqual(seen[0].headers["Authorization"], "Bearer fixture")
        client = httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(302, headers={"Location": "/x"})))
        with patch.object(explorer.httpx, "Client", return_value=client), self.assertRaises(BackendError):
            explorer.mcp_read(base, "logs", None, {}, "")
