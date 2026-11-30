import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class HomeStorageLayoutTests(unittest.TestCase):
    def test_dispatches_storage_command(self):
        launcher = (ROOT / "mem2-lme").read_text()
        self.assertIn('storage) exec "$ROOT/host_storage.sh"', launcher)

    def test_setup_and_runs_keep_caches_under_configured_root(self):
        setup = (ROOT / "setup.sh").read_text()
        nightly = (ROOT / "start_nightly.sh").read_text()
        for name in ("CACHE_ROOT", "DOCKER_DATA_ROOT", "CONTAINERD_DATA_ROOT"):
            self.assertIn(name, setup)
        self.assertIn("MEMORY_SUT_PORT=18950", setup)
        for name in ("XDG_CACHE_HOME", "PIP_CACHE_DIR", "UV_CACHE_DIR", "HF_HOME"):
            self.assertIn(name, nightly)

    def test_migration_covers_docker_and_containerd(self):
        migration = (ROOT / "host_storage.sh").read_text()
        self.assertIn("DockerRootDir", migration)
        self.assertIn("containerd config dump", migration)
        self.assertIn("/etc/docker/daemon.json", migration)
        self.assertIn("/etc/containerd/config.toml", migration)


if __name__ == "__main__":
    unittest.main()
