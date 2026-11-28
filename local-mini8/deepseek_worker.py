"""Canonical daily worker with local caches and durable history progress."""
from dataclasses import replace
from time import perf_counter

from evaluation.core.harness import EvalHarness
from evaluation.model_access import embedding_adapter, llm_adapter
from evaluation.model_access.common_call import append_audit, audit_path, current_model_call_context
from evaluation.model_access.llm_call import LLMCall
from evaluation.scripts import canonical_job_worker
from daily_query import query_job
from response_transport import LocalTransport, MAX_OUTPUT, NO_THINKING


class DailyLLMCall(LLMCall):
    def execute(self, request, context):
        extra = {**request.extra, "extra_body": NO_THINKING}
        extra.pop("thinking", None)
        effective = replace(request, max_tokens=MAX_OUTPUT, reasoning_effort=None, extra=extra)
        self._transport = LocalTransport(response_check=self._response_check)
        return super().execute(effective, context)


_native_ingest = EvalHarness.ingest


def recorded_ingest(harness, seeds):
    # A killed writer may have updated only one backend. Never replay that event
    # into this same allocation. Native job failure isolates dependent queries.
    path = audit_path().with_name("history-events.jsonl")
    if path.exists() and path.stat().st_size:
        raise RuntimeError("Interrupted history allocation: rebuild this history in a fresh run namespace.")
    add = harness.sut.add

    def recorded_add(*args, **kwargs):
        event = current_model_call_context().seed_key
        append_audit({"event": event, "state": "started"}, path)
        start = perf_counter()
        try:
            units = add(*args, **kwargs)
        except Exception as exc:
            append_audit({"event": event, "state": "failed", "error_class": type(exc).__name__}, path)
            raise
        append_audit({"event": event, "state": "written", "units": [str(u.id) for u in units],
                      "wall_ms": (perf_counter() - start) * 1000}, path)
        return units

    harness.sut.add = recorded_add
    try:
        return _native_ingest(harness, seeds)
    finally:
        harness.sut.add = add


if __name__ == "__main__":
    llm_adapter.LLMCall = DailyLLMCall
    embedding_adapter.HttpxTransport = LocalTransport
    EvalHarness.ingest = recorded_ingest
    canonical_job_worker._query_job = query_job
    raise SystemExit(canonical_job_worker.main())
