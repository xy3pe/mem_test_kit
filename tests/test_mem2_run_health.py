from __future__ import annotations

import ast
import importlib.util
import io
import json
import re
import statistics
import shlex
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path


SCRIPT_PATH = (
    Path(__file__).resolve().parents[1]
    / "mem2-run-health"
    / "scripts"
    / "check_mem2_run.py"
)


class Mem2RunHealthScriptTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        spec = importlib.util.spec_from_file_location("check_mem2_run", SCRIPT_PATH)
        if spec is None or spec.loader is None:
            raise RuntimeError(f"cannot load {SCRIPT_PATH}")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        cls.module = module
        cls.remote_script = module.REMOTE_SCRIPT


    def remote_function(self, name: str, *dependencies: str):
        tree = ast.parse(self.remote_script)
        required = {"read_json", name, *dependencies}
        nodes = [
            node
            for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name in required
        ]
        self.assertIn(name, {node.name for node in nodes})
        compiled = compile(
            ast.fix_missing_locations(ast.Module(body=nodes, type_ignores=[])),
            SCRIPT_PATH.as_posix(),
            "exec",
        )
        namespace: dict[str, object] = {
            "json": json,
            "Path": Path,
            "re": re,
            "statistics": statistics,
        }
        exec(compiled, namespace)
        return namespace[name]

    def test_metrics_token_comes_from_gateway_manifest_provider(self) -> None:
        token_for = self.remote_function("manifest_local_token")
        with tempfile.TemporaryDirectory() as directory:
            manifest = Path(directory) / "gateway-manifest.json"
            manifest.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "providers": {
                            "llm": {"local_tokens": ["llm-token"]},
                            "embedding": {"local_tokens": ["embedding-token"]},
                        },
                    }
                ),
                encoding="utf-8",
            )
            self.assertEqual(token_for(manifest, "llm"), "llm-token")
            self.assertEqual(token_for(manifest, "embedding"), "embedding-token")
            self.assertIsNone(token_for(manifest, "unknown"))

    def test_remote_helper_imports_aggregator_from_kit(self) -> None:
        module_root_for = self.remote_function("audit_module_root")
        with tempfile.TemporaryDirectory() as directory:
            kit = Path(directory)
            self.assertEqual(module_root_for(kit, {}), kit / "template")
            release = kit / "work" / "deploy" / "sealed"
            module = release / "evaluation" / "control" / "audit_observability.py"
            module.parent.mkdir(parents=True)
            module.touch()
            self.assertEqual(
                module_root_for(kit, {"PYTHONPATH": f"{release}:{kit / 'sut'}"}),
                release,
            )
        self.assertIn("if str(module_root) not in sys.path:", self.remote_script)
        self.assertIn("sys.path.insert(0, str(module_root))", self.remote_script)
        self.assertNotIn("if str(deploy) not in sys.path:", self.remote_script)

    def test_remote_helper_uses_kit_venv_python(self) -> None:
        command = self.module.build_remote_command(
            "/tmp/kit with spaces", 24.0, "/tmp/config.env", "/tmp/result"
        )
        self.assertEqual(
            shlex.split(command),
            [
                "/tmp/kit with spaces/work/.venv/bin/python",
                "-",
                "/tmp/kit with spaces",
                "24.0",
                "/tmp/config.env",
                "/tmp/result",
            ],
        )

    def test_explicit_result_bypasses_nightly_state(self) -> None:
        resolve = self.remote_function(
            "resolve_run_source", "state_path_for_config", "parse_env"
        )
        state, state_path, error = resolve(
            Path("/tmp/kit"), "", "/tmp/manual-run"
        )
        self.assertIsNone(state_path)
        self.assertIsNone(error)
        self.assertEqual(state["run_id"], "manual-run")
        self.assertEqual(state["result"], "/tmp/manual-run")

    def test_canonical_turn_progress_reports_distribution(self) -> None:
        progress = self.remote_function("canonical_turn_progress")(
            [(10, 100), (20, 100), (90, 100), (0, 0)]
        )
        self.assertEqual(progress["workers"], 3)
        self.assertEqual(progress["events_with_model_calls"], 120)
        self.assertEqual(progress["expected_turns"], 300)
        self.assertEqual(progress["median_pct"], 20.0)
        self.assertEqual(progress["max_pct"], 90.0)

    def test_canonical_progress_counts_distinct_known_input_events(self) -> None:
        measure = self.remote_function("canonical_events_with_model_calls")
        with tempfile.TemporaryDirectory() as directory:
            audit = Path(directory) / "api_audit.jsonl"
            self.assertIsNone(measure(audit, {"a", "b"}))
            audit.write_text(
                "\n".join(
                    json.dumps({"event": event, "seed_key": key})
                    for event, key in (
                        ("model_call_attempt", "a"),
                        ("model_call_attempt", "a"),
                        ("model_call_attempt", "unknown"),
                        ("content_policy_rejected", "b"),
                    )
                ) + '\n{"event":',
                encoding="utf-8",
            )
            self.assertEqual(measure(audit, {"a", "b"}), 1)

    def test_canonical_progress_excludes_query_workers(self) -> None:
        progress = self.remote_function(
            "canonical_history_progress", "canonical_events_with_model_calls"
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            history = root / "history.json"
            history.write_text('{"history":{"events":[{"event_id":"a"},{"event_id":"b"}]}}')
            (root / "api_audit.jsonl").write_text(
                '{"event":"model_call_attempt","seed_key":"a"}\n'
            )
            args = f"--history-artifact {history} --output-dir {root}"
            self.assertEqual(progress(f"/srv/canonical_job_worker.py history_build {args}"), (1, 2))
            self.assertIsNone(progress(f"/srv/canonical_job_worker.py query_eval {args}"))

    def test_report_distinguishes_upstream_responses_from_cooldown_events(self) -> None:
        out = io.StringIO()
        with redirect_stdout(out):
            self.module.print_report({
                "llm_rolling": {"upstream_429": 27, "rate_limit_failures": 8},
                "llm_proxy": {
                    "concurrency": {"active": 20, "limit": 20},
                    "key_pool": {"inflight": 15},
                    "policy": {"credential_max_inflight": {"a": 5, "b": 5, "c": 5}},
                },
            })
        self.assertIn("upstream_429=27 cooldown_events=8", out.getvalue())
        self.assertIn("admission=20/20 upstream_inflight=15", out.getvalue())
        self.assertIn("per_key=5", out.getvalue())

    def test_canonical_report_does_not_render_legacy_sample_metrics(self) -> None:
        out = io.StringIO()
        with redirect_stdout(out):
            self.module.print_report({
                "run": {
                    "status": "running",
                    "evaluation_jobs": {
                        "available": True,
                        "by_kind": {"query_eval": {"succeeded": 189, "queued": 1693}},
                    },
                    "target_samples": 0,
                    "valid": 0,
                },
            })
        self.assertIn('"succeeded": 189', out.getvalue())
        self.assertNotIn("progress valid=0/0", out.getvalue())
        self.assertNotIn("Top10=", out.getvalue())

    def test_canonical_terminal_gate_requires_matching_launcher_and_no_open_jobs(self) -> None:
        check = self.remote_function("canonical_completion_ready")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = root / "runtime"
            runtime.mkdir()
            launcher = runtime / "canonical-launcher.json"
            jobs = {"terminal": True, "failed": 0, "blocked": 0, "cancelled": 0}
            self.assertFalse(check(root, "run-1", "completed", jobs))
            launcher.write_text('{"run_id":"run-1","status":"completed"}')
            self.assertFalse(check(root, "run-1", "completed", jobs))
            (root / "report.json").write_text("{}")
            (root / "report.md").write_text("Report\n")
            self.assertFalse(check(root, "run-2", "completed", jobs))
            self.assertFalse(check(root, "run-1", "running", jobs))
            self.assertFalse(check(root, "run-1", "completed", {**jobs, "terminal": False}))
            self.assertFalse(check(root, "run-1", "completed", {**jobs, "failed": 1}))
            self.assertTrue(check(root, "run-1", "completed", jobs))

    def test_state_path_uses_explicit_config_base(self) -> None:
        state_path_for = self.remote_function(
            "state_path_for_config", "parse_env"
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "baseline.env"
            config.write_text(
                f"BASE='{root / 'sample60'}'\n",
                encoding="utf-8",
            )
            self.assertEqual(
                state_path_for(root / "kit", str(config)),
                (root / "sample60" / "nightly" / "state.json", None),
            )
            self.assertEqual(
                state_path_for(root / "kit", ""),
                (root / "kit" / "work" / "nightly" / "state.json", None),
            )


if __name__ == "__main__":
    unittest.main()
