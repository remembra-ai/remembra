"""scripts/maintenance/undo_entity_merges.py against merges made by the real worker on a real database."""

from __future__ import annotations

import importlib.util
import json
import shutil
import sqlite3
import stat
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from structlog.testing import capture_logs

from remembra.config import Settings
from remembra.core.time import utcnow
from remembra.services.sleep_time import SleepTimeWorker
from remembra.storage.database import Database

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "maintenance" / "undo_entity_merges.py"
SPEC = importlib.util.spec_from_file_location("undo_entity_merges_under_test", SCRIPT)
assert SPEC and SPEC.loader
script = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = script
SPEC.loader.exec_module(script)

# id: (name, aliases). "right" is the same thing as "keep"; "wrong" and "wrong2" are not.
ENTITIES: dict[str, tuple[str, list[str]]] = {
    "keep": ("$59.99", ["sale price"]),
    "wrong": ("$54.99", ["$59.99", "old price"]),
    "wrong2": ("$49.99", ["$59.99", "sale price"]),
    "right": ("$59.99", ["59.99 USD"]),
    "shop": ("Shop", []),
    "app": ("App", []),
}
LINKS = {
    "m-keep": ["keep"],
    "m-wrong": ["wrong"],
    "m-both": ["keep", "wrong"],
    "m-right": ["right", "wrong"],
    "m-two": ["wrong2"],
}
# id: (from, to, valid_from, valid_to)
EDGES = {
    "e1": ("shop", "keep", "2026-01-01", None),
    "e2": ("shop", "wrong", "2026-01-02", None),  # duplicates e1 once merged
    "e3": ("wrong", "app", "2026-01-03", None),
    "e4": ("keep", "wrong", "2026-01-04", None),  # points at itself once merged
    "e5": ("shop", "right", "2026-01-05", None),  # a true duplicate of e1
    "e6": ("shop", "wrong", "2025-01-01", "2025-06-01"),  # history
    "e7": ("shop", "wrong2", "2026-01-06", None),
}
MERGES = [("keep", "wrong"), ("keep", "right"), ("keep", "wrong2")]


def rows(path: Path, sql: str) -> list[tuple[Any, ...]]:
    conn = sqlite3.connect(path)
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def state(path: Path) -> dict[str, Any]:
    entities = {
        i: (name, json.loads(aliases)) for i, name, aliases in rows(path, "SELECT id, canonical_name, aliases FROM entities")
    }
    return {
        "entities": entities,
        "links": sorted(rows(path, "SELECT memory_id, entity_id, confidence FROM memory_entities")),
        "edges": sorted(rows(path, "SELECT id, from_entity_id, to_entity_id, valid_to, superseded_by FROM relationships")),
    }


@pytest.fixture()
async def merged(tmp_path: Path) -> SimpleNamespace:
    """A database before (``backup``) and after (``db``) three merges, with their log lines."""
    path = tmp_path / "live.db"
    db = Database(str(path))
    await db.connect()
    await db.init_schema()
    now = utcnow().isoformat()
    async with db.transaction():
        for i, (name, aliases) in ENTITIES.items():
            await db.conn.execute(
                "INSERT INTO entities (id, user_id, project_id, canonical_name, aliases, type, created_at, updated_at)"
                " VALUES (?, 'u', 'p', ?, ?, 'money', 't0', 't0')",
                (i, name, json.dumps(aliases)),
            )
        for memory in [*LINKS, "m-new"]:
            await db.conn.execute(
                "INSERT INTO memories (id, user_id, project_id, content, created_at, updated_at) VALUES (?, 'u', 'p', 'x', ?, ?)",
                (memory, now, now),
            )
        for n, (memory, linked) in enumerate(LINKS.items()):
            for i in linked:
                await db.conn.execute("INSERT INTO memory_entities VALUES (?, ?, ?)", (memory, i, 0.5 + n / 10))
        for i, (source, target, start, end) in EDGES.items():
            await db.conn.execute(
                "INSERT INTO relationships (id, from_entity_id, to_entity_id, type, created_at, valid_from, valid_to)"
                " VALUES (?, ?, ?, 'sells', ?, ?, ?)",
                (i, source, target, start, start, end),
            )
    await db.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    backup = tmp_path / "before.db"
    shutil.copy(path, backup)

    service = SimpleNamespace(db=db, qdrant=None, embeddings=None, consolidator=None, entity_matcher=None)
    worker = SleepTimeWorker(settings=Settings(openai_api_key="t"), memory_service=service)
    lines = []
    for keep, delete in MERGES:
        with capture_logs() as logs:
            assert await worker._merge_entities(keep, delete, reason="alias")
        lines += [{**entry, "timestamp": utcnow().isoformat() + "Z"} for entry in logs if entry["event"] == "entities_merged"]
    await db.close()
    log = tmp_path / "merges.jsonl"
    log.write_text("".join(json.dumps(line) + "\n" for line in lines))
    assert len(lines) == 3 and set(state(path)["entities"]) == {"keep", "shop", "app"}
    return SimpleNamespace(db=path, backup=backup, log=log, dir=tmp_path)


def run(
    m: SimpleNamespace, capsys: pytest.CaptureFixture[str], *ids: str, apply: bool = True, copy: str = "safety.db"
) -> dict[str, Any]:
    wanted = m.dir / "ids.txt"
    wanted.write_text("\n".join(ids) + "\n")
    args = ["--db", str(m.db), "--backup", str(m.backup), "--merges", str(m.log), "--ids-file", str(wanted)]
    assert script.main([*args, *(["--apply", "--safety-copy", str(m.dir / copy)] if apply else [])]) == 0
    return json.loads(capsys.readouterr().out)


async def test_undoing_every_merge_gives_the_old_database_back(
    merged: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    before = state(merged.backup)

    report = run(merged, capsys, "wrong", "wrong2", "right")

    after = state(merged.db)
    assert (report["entities"], report["skipped"]) == (3, {})
    assert after == before
    assert rows(merged.db, "PRAGMA foreign_key_check") == []


async def test_the_right_merge_stays_when_the_wrong_ones_are_undone(
    merged: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    run(merged, capsys, "wrong", "wrong2")

    after = state(merged.db)
    assert after["entities"] == {
        "keep": ("$59.99", ["sale price", "59.99 USD"]),
        **{i: ENTITIES[i] for i in ("wrong", "wrong2", "shop", "app")},
    }
    links: dict[str, list[str]] = {}
    for memory, holder, _ in after["links"]:
        links.setdefault(memory, []).append(holder)
    # m-right was linked to the entity that stays merged, so it stays on "keep" as well.
    assert links == {
        "m-keep": ["keep"],
        "m-wrong": ["wrong"],
        "m-both": ["keep", "wrong"],
        "m-right": ["keep", "wrong"],
        "m-two": ["wrong2"],
    }
    edges = {e[0]: e[1:] for e in after["edges"]}
    assert {i: e[:2] for i, e in edges.items()} == {
        i: tuple("keep" if end == "right" else end for end in EDGES[i][:2]) for i in EDGES
    }
    # e1 and e5 are the same relationship for good; the rest is open again, and history is untouched.
    assert [i for i, e in edges.items() if e[2] is None] == ["e2", "e3", "e4", "e5", "e7"]
    assert edges["e1"][3] == "e5" and edges["e6"][2:] == ("2025-06-01", None)


async def test_what_was_stored_after_the_merge_is_kept(merged: SimpleNamespace, capsys: pytest.CaptureFixture[str]) -> None:
    conn = sqlite3.connect(merged.db)
    with conn:
        conn.execute("INSERT INTO memory_entities VALUES ('m-new', 'keep', 1.0)")
        conn.execute("DELETE FROM memories WHERE id = 'm-wrong'")
        conn.execute("DELETE FROM memory_entities WHERE memory_id = 'm-wrong'")
        conn.execute("UPDATE relationships SET valid_to = '2099-01-01' WHERE id = 'e3'")  # ended by someone, not by a merge
        aliases = json.loads(conn.execute("SELECT aliases FROM entities WHERE id = 'keep'").fetchone()[0])
        conn.execute("UPDATE entities SET aliases = ? WHERE id = 'keep'", (json.dumps([*aliases, "new name"]),))
    conn.close()

    run(merged, capsys, "wrong", "wrong2")

    after = state(merged.db)
    assert ("m-new", "keep", 1.0) in after["links"]
    assert not [link for link in after["links"] if link[0] == "m-wrong"]
    assert {e[0]: e[1:] for e in after["edges"]}["e3"] == ("wrong", "app", "2099-01-01", None)
    assert after["entities"]["keep"][1] == ["sale price", "59.99 USD", "new name"]
    assert rows(merged.db, "PRAGMA foreign_key_check") == []


async def test_a_dry_run_writes_nothing_and_prints_no_names(merged: SimpleNamespace, capsys: pytest.CaptureFixture[str]) -> None:
    before = state(merged.db)
    report = run(merged, capsys, "wrong", apply=False)
    assert state(merged.db) == before
    assert report["applied"] is False and report["entities"] == 1 and report["memory_links"] == 3
    assert "$" not in json.dumps(report) and "price" not in json.dumps(report)
    assert run(merged, capsys, "wrong") == {**report, "applied": True}


async def test_a_second_run_changes_nothing(merged: SimpleNamespace, capsys: pytest.CaptureFixture[str]) -> None:
    run(merged, capsys, "wrong")
    once = state(merged.db)
    report = run(merged, capsys, "wrong", "nobody", copy="second.db")
    assert state(merged.db) == once
    assert report["skipped"] == {"nobody": "not in the merge log", "wrong": "already there"}
    # And undoing the rest later still ends where undoing all at once does.
    run(merged, capsys, "wrong2", "right", copy="third.db")
    assert state(merged.db) == state(merged.backup)


async def test_the_safety_copy_is_complete_private_and_required(
    merged: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    before = state(merged.db)
    run(merged, capsys, "wrong")
    copy = merged.dir / "safety.db"
    assert state(copy) == before
    assert stat.S_IMODE(copy.stat().st_mode) == 0o600
    after = state(merged.db)
    with pytest.raises(SystemExit):  # never overwrites an older copy
        run(merged, capsys, "wrong2")
    with pytest.raises(SystemExit):
        script.main(["--db", "x", "--backup", "x", "--merges", "x", "--ids-file", "x", "--apply"])
    assert state(merged.db) == after


async def test_a_failure_half_way_changes_nothing(
    merged: SimpleNamespace, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    before = state(merged.db)
    real = script.undo

    def broken(*args: Any) -> Any:
        report, statements = real(*args)
        return report, [*statements, ("INSERT INTO no_such_table VALUES (1)", ())]

    monkeypatch.setattr(script, "undo", broken)
    with pytest.raises(SystemExit, match="nothing was changed"):
        run(merged, capsys, "wrong")
    assert state(merged.db) == before


async def test_a_cut_short_log_line_is_refused(merged: SimpleNamespace, capsys: pytest.CaptureFixture[str]) -> None:
    lines = [json.loads(line) for line in merged.log.read_text().splitlines()]
    lines[0]["memory_ids"].pop()
    merged.log.write_text("".join(json.dumps(line) + "\n" for line in lines))
    before = state(merged.db)
    assert run(merged, capsys, "wrong")["skipped"] == {"wrong": "the log line does not list every id"}
    assert state(merged.db) == before
