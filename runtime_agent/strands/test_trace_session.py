"""Task-scoped trace session id, exercised through the real streaming bridge."""

import asyncio

import httpx
from bedrock_agentcore.runtime import BedrockAgentCoreApp
from opentelemetry import baggage, context, trace
from opentelemetry.processor.baggage import ALLOW_ALL_BAGGAGE_KEYS, BaggageSpanProcessor
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from trace_session import set_trace_session_id

USER_SESSION = "user-workspace-session-0000000000000"


def _run(task_ids):
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(BaggageSpanProcessor(ALLOW_ALL_BAGGAGE_KEYS))
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer(__name__)
    app = BedrockAgentCoreApp()

    @app.entrypoint
    async def handler(payload):
        set_trace_session_id(payload["task"])
        with tracer.start_as_current_span(f"first:{payload['task']}"):
            yield {"data": 1}
        await asyncio.sleep(0.01)
        with tracer.start_as_current_span(f"after-yield:{payload['task']}"):
            yield {"data": 2}

    async def server(scope, receive, send):
        # ADOT puts the runtime session header in baggage and opens a server span.
        token = context.attach(baggage.set_baggage("session.id", USER_SESSION))
        try:
            with tracer.start_as_current_span("server"):
                await app(scope, receive, send)
        finally:
            context.detach(token)

    async def call():
        transport = httpx.ASGITransport(app=server)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await asyncio.gather(
                *(client.post("/invocations", json={"task": t}) for t in task_ids)
            )

    responses = asyncio.run(call())
    assert all(r.status_code == 200 and r.text.count("data: ") == 2 for r in responses)
    return exporter.get_finished_spans()


def _session_ids(spans, prefix):
    return {s.name: s.attributes.get("session.id") for s in spans if s.name.startswith(prefix)}


def test_each_task_gets_its_own_trace_session():
    spans = _run(["task-a", "task-b"])

    for prefix in ("first:", "after-yield:"):
        assert _session_ids(spans, prefix) == {
            f"{prefix}task-a": "task-a",
            f"{prefix}task-b": "task-b",
        }
    assert sorted(s.attributes["session.id"] for s in spans if s.name == "server") == [
        "task-a",
        "task-b",
    ]


def test_without_a_task_id_the_runtime_session_is_kept():
    spans = _run([""])

    assert {s.attributes["session.id"] for s in spans} == {USER_SESSION}
    assert trace.get_current_span().get_span_context().is_valid is False
