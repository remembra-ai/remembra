"""Tracing must not break the API it observes.

Needs the optional extra: pip install 'remembra[tracing]'. Skipped without it.
"""

from __future__ import annotations

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

pytest.importorskip("opentelemetry.instrumentation.fastapi")

from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from remembra.core.tracing import instrument_app


def test_instrumented_app_serves_included_routers_and_names_the_route(monkeypatch: pytest.MonkeyPatch) -> None:
    """Routers nested as in main.py: old instrumentation raised AttributeError on
    them, and later versions put the raw path (with its ids) in the span."""
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(trace, "get_tracer_provider", lambda: provider)

    app = FastAPI()
    instrument_app(app)
    memories = APIRouter(prefix="/memories")

    @memories.get("/{memory_id}")
    def read(memory_id: str) -> dict[str, str]:
        return {"id": memory_id}

    api_router = APIRouter()
    api_router.include_router(memories, prefix="/api/v1")
    app.include_router(api_router)

    response = TestClient(app).get("/api/v1/memories/m1")

    assert response.status_code == 200
    assert response.json() == {"id": "m1"}
    server_spans = [s for s in exporter.get_finished_spans() if s.kind is trace.SpanKind.SERVER]
    assert [s.name for s in server_spans] == ["GET /api/v1/memories/{memory_id}"]
    assert (server_spans[0].attributes or {})["http.route"] == "/api/v1/memories/{memory_id}"
