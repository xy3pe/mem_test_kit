import unittest

from template.evaluation.contracts.events import (
    Event,
    EventActor,
    EventContext,
    EventContractError,
    serialize_event,
)
from template.evaluation.contracts.specs import ArtifactRef

HASH = "b" * 64


def event(payload: dict) -> Event:
    return Event(
        schema_version=1,
        event_id="event-1",
        event_type="stage.completed",
        actor=EventActor.BUSINESS,
        occurred_at="2026-10-23T00:00:00+00:00",
        context=EventContext(
            run_id="run-1",
            sample_id=0,
            stage_execution_id="exec-1",
            stage_name="extract",
        ),
        payload=payload,
    )


class EventSchemaTests(unittest.TestCase):
    def test_event_is_canonical_and_contains_artifact_metadata(self) -> None:
        artifact = ArtifactRef("stage/result.json", HASH, 12, "application/json")
        first = serialize_event(event({"artifacts": [artifact], "ok": True}))
        second = serialize_event(event({"ok": True, "artifacts": [artifact]}))
        self.assertEqual(first, second)
        self.assertIn(b'"sha256":"' + HASH.encode("ascii") + b'"', first)

    def test_secret_fields_are_rejected_recursively(self) -> None:
        with self.assertRaises(EventContractError):
            event({"request": {"api_key": "not-stored"}})
        with self.assertRaises(EventContractError):
            event({"headers": [{"Authorization": "Bearer secret"}]})


if __name__ == "__main__":
    unittest.main()
