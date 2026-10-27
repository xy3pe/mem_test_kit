from __future__ import annotations

import importlib.util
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

    def test_remote_helper_imports_aggregator_from_kit(self) -> None:
        self.assertIn("module_root = kit / \"template\"", self.remote_script)
        self.assertIn("if str(module_root) not in sys.path:", self.remote_script)
        self.assertIn("sys.path.insert(0, str(module_root))", self.remote_script)
        self.assertNotIn("if str(deploy) not in sys.path:", self.remote_script)


if __name__ == "__main__":
    unittest.main()
