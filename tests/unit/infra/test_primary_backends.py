import json
import unittest
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[3]


class PrimaryBackendComposeTests(unittest.TestCase):
    def test_elasticsearch_defaults_to_one_primary_and_no_replica(self):
        template = json.loads(
            (ROOT / "infra/elasticsearch-index-template.json").read_text(
                encoding="utf-8"
            )
        )
        settings = template["template"]["settings"]["index"]
        self.assertEqual(settings, {
            "number_of_shards": 1,
            "number_of_replicas": 0,
        })

    def test_redis_is_persistent_and_supports_canonical_databases(self):
        compose = yaml.safe_load(
            (ROOT / "infra/docker-compose.yml").read_text(encoding="utf-8")
        )
        command = compose["services"]["redis"]["command"]
        self.assertIn("--appendonly", command)
        self.assertEqual(command[command.index("--appendonly") + 1], "yes")
        self.assertIn("--appendfsync", command)
        self.assertEqual(command[command.index("--appendfsync") + 1], "everysec")
        self.assertIn("--databases", command)
        self.assertEqual(command[command.index("--databases") + 1], "32")
        self.assertIn("--bind", command)
        self.assertEqual(command[command.index("--bind") + 1], "0.0.0.0")
        self.assertIn("--protected-mode", command)
        self.assertEqual(
            command[command.index("--protected-mode") + 1],
            "no",
        )


if __name__ == "__main__":
    unittest.main()
