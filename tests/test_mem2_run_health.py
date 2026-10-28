from __future__ import annotations

import ast
import importlib.util
import json
import re
import tempfile
import unittest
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
        self.assertIn("module_root = kit / \"template\"", self.remote_script)
        self.assertIn("if str(module_root) not in sys.path:", self.remote_script)
        self.assertIn("sys.path.insert(0, str(module_root))", self.remote_script)
        self.assertNotIn("if str(deploy) not in sys.path:", self.remote_script)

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
