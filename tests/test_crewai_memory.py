"""RemembraMemory: CrewAI's unified memory kept in Remembra.

Real CrewAI, real API routes, ``MemoryService`` and SQLite keyword search
(``agent_api_harness``); one test adds a real in-memory Qdrant. Skipped without CrewAI.
"""

from __future__ import annotations

import re
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("crewai.memory.unified_memory")

from crewai import Agent, Crew, Task  # noqa: E402
from crewai.events.event_bus import crewai_event_bus  # noqa: E402
from crewai.events.types.memory_events import MemorySaveFailedEvent  # noqa: E402
from crewai.llms.base_llm import BaseLLM  # noqa: E402
from crewai.memory.unified_memory import Memory as CrewAIMemory  # noqa: E402

from remembra.client.memory import MemoryError  # noqa: E402
from remembra.integrations.crewai import RemembraMemory  # noqa: E402
from tests.agent_api_harness import build_api  # noqa: E402


@pytest.fixture()
def api(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("CREWAI_DISABLE_TELEMETRY", "true")
    monkeypatch.setenv("CREWAI_STORAGE_DIR", str(tmp_path / "crewai"))
    yield from build_api(tmp_path)


def _memory(api: dict[str, Any], *, client: dict[str, Any] | None = None, **options: Any) -> RemembraMemory:
    memory = RemembraMemory(**options)
    memory.storage.client = api["make_client"](**(client or {}))
    return memory


def _contents(matches: list[Any]) -> list[str]:
    return [m.record.content for m in matches]


def test_no_local_store_llm_or_embedder_is_needed(api, tmp_path) -> None:
    memory = _memory(api)
    memory.remember("The launch is on Friday")
    memory.recall("launch")
    assert isinstance(memory, CrewAIMemory)
    assert memory._storage is memory.storage
    assert memory._llm_instance is None and memory._embedder_instance is None
    assert not (tmp_path / "crewai" / "memory").exists()


def test_a_record_comes_back_as_it_was_saved(api) -> None:
    memory = _memory(api, root_scope="/crew/research")
    saved = memory.remember(
        "Acme charges 40 dollars per seat",
        scope="pricing",
        categories=["competitor", "price"],
        metadata={"page": 3, "quality": 0.8, "nested": {"a": [1, 2]}},
        importance=0.9,
        source="alice",
    )
    got = memory.storage.get_record(saved.id)
    assert got.content == "Acme charges 40 dollars per seat"
    assert got.scope == saved.scope == "/crew/research/pricing"
    assert got.categories == ["competitor", "price"]
    assert got.metadata == {"page": 3, "quality": 0.8, "nested": {"a": [1, 2]}}
    assert got.importance == 0.9 and got.source == "alice" and got.private is False
    assert got.created_at.tzinfo is None


def test_recall_waits_for_background_saves(api) -> None:
    memory = _memory(api)
    assert memory.remember_many(["Budget is 9000 dollars", "Deadline is in March"]) == []
    assert _contents(memory.recall("what is the budget")) == ["Budget is 9000 dollars"]


def test_recall_stays_inside_its_scope(api) -> None:
    memory = _memory(api)
    memory.remember("alpha budget", scope="/crew/a")
    memory.remember("beta budget", scope="/crew/ab")
    memory.remember("nested budget", scope="/crew/a/agent/writer")
    assert set(_contents(memory.recall("budget", scope="/crew/a"))) == {"alpha budget", "nested budget"}
    assert set(_contents(memory.scope("/crew/ab").recall("budget"))) == {"beta budget"}
    both = memory.slice(["/crew/ab", "/crew/a/agent"]).recall("budget")
    assert set(_contents(both)) == {"beta budget", "nested budget"}


def test_recall_filters_categories_private_and_limit(api) -> None:
    memory = _memory(api)
    memory.remember("budget one", categories=["money"])
    memory.remember("budget two", categories=["other"])
    memory.remember("budget secret", private=True, source="alice")
    assert _contents(memory.recall("budget", categories=["money"])) == ["budget one"]
    assert "budget secret" not in _contents(memory.recall("budget"))
    assert "budget secret" not in _contents(memory.recall("budget", source="bob"))
    assert "budget secret" in _contents(memory.recall("budget", source="alice"))
    assert "budget secret" in _contents(memory.recall("budget", include_private=True))
    assert len(memory.recall("budget", limit=1)) == 1
    assert memory.recall("   ") == []


def test_other_memories_are_never_returned_or_deleted(api) -> None:
    app = api["make_client"]()
    note = app.store("App note: budget review is on Monday", skip_extraction=True)
    other = _memory(api, client={"project": "elsewhere"}, project="elsewhere")
    other.remember("budget in another project")

    memory = _memory(api)
    memory.remember("crew budget")
    assert _contents(memory.recall("budget")) == ["crew budget"]
    assert memory.storage.get_record(note.id) is None
    assert memory.forget(record_ids=[note.id]) == 0
    memory.reset_all()
    assert memory.recall("budget") == []
    assert app.get(note.id)["content"].startswith("App note")
    assert _contents(other.recall("budget")) == ["budget in another project"]


def test_reset_is_limited_to_the_root_scope_and_reaches_every_page(api) -> None:
    mine, theirs = _memory(api, root_scope="/crew/a"), _memory(api, root_scope="/crew/b")
    for i in range(130):  # more than one list page (100) and one recall (50)
        mine.remember(f"mine {i}")
    theirs.remember("theirs")
    mine.reset()
    assert mine.list_records() == []
    assert [r.content for r in theirs.list_records()] == ["theirs"]


def test_forget_by_category_age_and_metadata(api) -> None:
    memory = _memory(api)
    memory.remember("one", categories=["x"], metadata={"k": 1})
    memory.remember("two", categories=["y"], metadata={"k": 2})
    memory.remember("three", categories=["y"], metadata={"k": 3})
    assert memory.forget(older_than=datetime.now(UTC) - timedelta(days=1)) == 0
    assert memory.forget(categories=["x"]) == 1
    assert memory.forget(metadata_filter={"k": 2}) == 1
    assert [r.content for r in memory.list_records()] == ["three"]
    assert memory.forget(older_than=datetime.now(UTC) + timedelta(days=1)) == 1


def test_scopes_and_categories_are_listed(api) -> None:
    memory = _memory(api)
    memory.remember("one", scope="/crew/a/x", categories=["c1"])
    memory.remember("two", scope="/crew/b", categories=["c1", "c2"])
    assert memory.list_scopes("/") == ["/crew"]
    assert memory.list_scopes("/crew") == ["/crew/a", "/crew/b"]
    assert memory.list_categories() == {"c1": 2, "c2": 1}
    assert memory.info("/crew").record_count == 2
    assert "/crew/a/x (1 records)" in memory.tree()
    assert memory.info("/none").record_count == 0


def test_update_changes_only_what_is_given_and_moves_scope(api) -> None:
    memory = _memory(api)
    record = memory.remember("Budget is 9000", scope="/crew/a/deep", categories=["money"], importance=0.7)
    memory.update(record.id, content="Budget is 9500", scope="/crew")
    got = memory.storage.get_record(record.id)
    assert (got.content, got.scope, got.categories, got.importance) == ("Budget is 9500", "/crew", ["money"], 0.7)
    assert memory.recall("budget", scope="/crew/a") == []
    assert len(memory.recall("budget", scope="/crew")) == 1
    with pytest.raises(ValueError, match="Record not found"):
        memory.update("01ARZ3NDEKTSV4RRFFQ69G5FAV", content="x")


def test_read_only_saves_nothing(api) -> None:
    writer, reader = _memory(api), _memory(api, read_only=True)
    record = writer.remember("budget")
    assert reader.remember("more") is None and reader.remember_many(["more"]) == []
    assert reader.update(record.id, content="changed").content == "budget"
    assert _contents(reader.recall("budget")) == ["budget"]


def test_a_failed_save_is_raised_or_reported_never_silent(api) -> None:
    memory = _memory(api)

    def refuse(**_: Any) -> Any:
        raise MemoryError("limit reached", 429)

    memory.storage.client.store = refuse
    with pytest.raises(MemoryError):
        memory.remember("x")
    failures: list[str] = []
    with crewai_event_bus.scoped_handlers():

        @crewai_event_bus.on(MemorySaveFailedEvent)
        def _on_failure(_source: Any, event: Any) -> None:
            failures.append(event.error)

        memory.remember_many(["y"])
        memory.drain_writes()
        deadline = time.monotonic() + 10  # CrewAI emits this from a callback after the save ends
        while not failures and time.monotonic() < deadline:
            time.sleep(0.02)
    assert any("limit reached" in f for f in failures)


def test_a_long_task_result_is_split_not_cut(api) -> None:
    memory = _memory(api)
    text = "word " * 24_000  # 120,000 characters; the server takes 50,000
    parts = memory.extract_memories(text)
    assert "".join(parts) == text and max(map(len, parts)) <= 50_000
    assert memory.extract_memories("  ") == []


def test_the_api_key_is_not_shown_or_serialised() -> None:
    memory = RemembraMemory(api_key="rem_secret_value")
    assert "rem_secret_value" not in repr(memory)
    assert "rem_secret_value" not in memory.model_dump_json()


class _ScriptedLLM(BaseLLM):
    """Answers every call with a final answer, and keeps what it was sent."""

    def call(self, messages: Any, *args: Any, **kwargs: Any) -> str:
        _SENT.append(messages if isinstance(messages, str) else "\n".join(str(m.get("content")) for m in messages))
        return "Thought: I know this.\nFinal Answer: Acme charges 40 dollars per seat"

    def supports_function_calling(self) -> bool:
        return False


_SENT: list[str] = []


def _crew(memory: RemembraMemory, description: str) -> Crew:
    agent = Agent(role="Researcher", goal="Find prices", backstory="Careful", llm=_ScriptedLLM(model="scripted"))
    task = Task(description=description, expected_output="One line", agent=agent)
    return Crew(agents=[agent], tasks=[task], memory=memory)


def _run_crew(memory: RemembraMemory, description: str) -> str:
    return str(_crew(memory, description).kickoff())


def test_a_crew_remembers_across_runs(api) -> None:
    """The documented wiring: the first crew's result reaches the second crew's prompt."""
    _SENT.clear()
    first = _run_crew(_memory(api, root_scope="/crew/pricing"), "Find what Acme charges per seat")
    assert "40 dollars" in first
    records = _memory(api).list_records()
    assert len(records) == 1 and "40 dollars per seat" in records[0].content
    assert records[0].scope == "/crew/pricing/agent/researcher"

    _SENT.clear()
    _run_crew(_memory(api, root_scope="/crew/pricing"), "Compare Acme seat prices with ours")
    first_result = re.compile(r"Task: Find what Acme charges per seat.*Result: .*40 dollars per seat", re.DOTALL)
    assert any(first_result.search(text) for text in _SENT)


def test_copies_of_a_crew_share_its_memory(api) -> None:
    """``kickoff_for_each`` runs each input on a copy of the crew."""
    memory = _memory(api)
    _crew(memory, "Find the seat price of {rival}").kickoff_for_each(inputs=[{"rival": "Acme"}, {"rival": "Globex"}])
    saved = " ".join(r.content for r in memory.list_records())
    assert "price of Acme" in saved and "price of Globex" in saved


def test_one_agent_can_have_its_own_memory(api) -> None:
    memory = _memory(api, root_scope="/agent/solo")
    agent = Agent(role="Solo", goal="g", backstory="b", llm=_ScriptedLLM(model="scripted"), memory=memory)
    Crew(agents=[agent], tasks=[Task(description="Find the price", expected_output="x", agent=agent)]).kickoff()
    assert [r.scope for r in memory.list_records()] == ["/agent/solo/agent/solo"]


def test_a_given_llm_splits_the_result_into_facts(api, monkeypatch) -> None:
    seen: list[Any] = []
    monkeypatch.setattr(
        "crewai.memory.unified_memory.extract_memories_from_content",
        lambda text, llm: seen.append(llm) or ["fact one", "fact two"],
    )
    llm = _ScriptedLLM(model="scripted")
    assert _memory(api, llm=llm).extract_memories("a long result") == ["fact one", "fact two"]
    assert len(seen) == 1
    assert _memory(api).extract_memories("a long result") == ["a long result"] and len(seen) == 1


def test_the_guide_runs_as_written(api, monkeypatch) -> None:
    """The code a reader copies from docs/integrations/crewai.md, on this CrewAI version."""
    guide = (Path(__file__).parents[1] / "docs" / "integrations" / "crewai.md").read_text()
    current = guide[: guide.index("## Older CrewAI versions")]
    crew_code, direct_code = re.findall(r"```python\n(.*?)```", current, re.DOTALL)
    monkeypatch.setattr(
        "remembra.integrations.crewai_memory.RemembraClient",
        lambda **options: api["make_client"](project=options["project"]),
    )
    # The reader's agent uses their own model; this one has a scripted stand-in.
    crew_code = crew_code.replace('backstory="Careful and brief"', 'backstory="Careful and brief", llm=scripted')
    scope: dict[str, Any] = {"scripted": _ScriptedLLM(model="scripted")}
    exec(crew_code, scope)  # noqa: S102
    saved = scope["memory"].list_records()
    assert len(saved) == 1 and saved[0].scope == "/crew/research/agent/researcher"

    printed: list[Any] = []
    scope["print"] = lambda *args: printed.append(args)
    exec(direct_code, scope)  # noqa: S102
    assert any("Acme charges $40 per seat" in str(text) for _score, text in printed)
    assert scope["memory"].list_records() == []


class _WordEmbeddings:
    """A vector per text with one slot per word, so texts that share words are close."""

    async def embed(self, text: str) -> list[float]:
        vector = [0.0] * 256
        for word in re.findall(r"[a-z]+", text.lower()):
            vector[sum(ord(c) * 31**i for i, c in enumerate(word)) % 256] += 1.0
        return vector


def test_scope_filters_reach_a_real_vector_search(api) -> None:
    from qdrant_client import AsyncQdrantClient

    from remembra.config import Settings
    from remembra.storage.qdrant import QdrantStore

    service = api["app"].state.memory_service

    async def _setup() -> None:
        store = QdrantStore(Settings(openai_api_key="test", embedding_dimensions=256))
        store._client = AsyncQdrantClient(":memory:")
        await store.init_collection()
        service.qdrant, service.embeddings = store, _WordEmbeddings()

    api["http"].portal.call(_setup)
    memory = _memory(api)
    memory.remember("quarterly budget numbers", scope="/crew/a/agent/writer", metadata={"page": 1})
    memory.remember("quarterly budget numbers again", scope="/crew/ab")
    api["make_client"]().store("quarterly budget numbers from the app", skip_extraction=True)
    found = memory.recall("quarterly budget numbers", scope="/crew/a")
    assert _contents(found) == ["quarterly budget numbers"]
    assert found[0].record.metadata == {"page": 1} and 0 < found[0].score <= 1
    assert memory.recall("zebra", scope="/crew/a") == []
