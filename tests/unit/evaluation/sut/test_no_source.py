import unittest
from types import SimpleNamespace

from template.evaluation.sut.no_source import no_source_extraction


class NoSourceExtractionTests(unittest.TestCase):
    def test_procedural_persist_strips_source_before_write(self):
        from jiuwen_memory.construction.evolver_impl.orchestrating_evolver import (
            OrchestratingEvolver,
        )

        class FakeEvolver:
            @staticmethod
            def _is_procedural(units):
                return True

            def _persist(self, units):
                self.persisted = units
                return [unit.id for unit in units]

        fake = FakeEvolver()
        actual = OrchestratingEvolver._evolve_extract

        def fake_original(self, units):
            return self._persist(
                [
                    SimpleNamespace(
                        id="unit-1",
                        source_ref="raw-source",
                        system_metadata={"evidence": "raw"},
                    )
                ]
            )

        OrchestratingEvolver._evolve_extract = fake_original
        try:
            with no_source_extraction():
                OrchestratingEvolver._evolve_extract(fake, [])
        finally:
            OrchestratingEvolver._evolve_extract = actual

        persisted = fake.persisted[0]
        self.assertIsNone(persisted.source_ref)
        self.assertNotIn("evidence", persisted.system_metadata)
        self.assertEqual(persisted.system_metadata["source_retained"], "false")


if __name__ == "__main__":
    unittest.main()
