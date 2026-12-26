"""The sleep-time entity pass merges only entities that are the same one, and keeps aliases readable.

At bd612c65 the pass (on by default, every 6 hours) merged any two entities of
one type in one project when one name contained the other, so "Sam",
"Samantha Reed" and "Sam Altman" became a single entity and "Go" joined
"Google". A merge deletes an entity and moves its memory links, and nothing
undoes it. The merge also joined the two JSON alias arrays with a comma
(``["Sammy"],["Ms. Reed"]``), which is not JSON, so the server read the kept
entity's aliases as empty from then on.

At 4c2d30ec it also merged on an alias. Most aliases come from the extraction
model, and in the first live run at least 15 of 73 such merges were wrong ("$54.99"
listed "$59.99"). Now only an equal name merges.

Everything here runs the real worker on the real Database (SQLite on disk).
"""

from __future__ import annotations

import json
from itertools import permutations
from types import SimpleNamespace
from typing import Any

import pytest
from structlog.testing import capture_logs

from remembra.config import Settings
from remembra.core.time import utcnow
from remembra.models.memory import Entity
from remembra.services.sleep_time import SleepTimeWorker, parse_entity_aliases
from remembra.storage.database import Database

USER = "u1"


@pytest.fixture()
async def db(tmp_path):
    database = Database(str(tmp_path / "merge.db"))
    await database.connect()
    await database.init_schema()
    yield database
    await database.close()


def _worker(db: Database) -> SleepTimeWorker:
    service = SimpleNamespace(db=db, qdrant=None, embeddings=None, consolidator=None, entity_matcher=None)
    return SleepTimeWorker(settings=Settings(openai_api_key="t"), memory_service=service)


async def _entity(db: Database, name: str, aliases: list[str] | None = None, *, kind: str = "person", project: str = "p1") -> str:
    entity = Entity(canonical_name=name, type=kind, aliases=aliases or [])
    await db.save_entity(entity, USER, project)
    return entity.id


async def _memory(db: Database, memory_id: str) -> None:
    await db.save_memory_metadata(
        memory_id=memory_id,
        user_id=USER,
        project_id="p1",
        content=f"text of {memory_id}",
        extracted_facts=[],
        metadata={},
        created_at=utcnow(),
        expires_at=None,
    )


async def _names(db: Database) -> dict[str, Any]:
    cursor = await db.conn.execute(
        "SELECT canonical_name, aliases FROM entities WHERE user_id = ? ORDER BY canonical_name", (USER,)
    )
    return {row[0]: row[1] for row in await cursor.fetchall()}


async def test_a_name_inside_another_name_is_not_merged(db: Database) -> None:
    for name in ("Sam", "Samantha Reed", "Sam Altman"):
        await _entity(db, name)
    await _entity(db, "Go", kind="technology")
    await _entity(db, "Google", kind="technology")

    merged = await _worker(db)._entity_resolution_pass(USER)

    assert merged == 0
    assert set(await _names(db)) == {"Sam", "Samantha Reed", "Sam Altman", "Go", "Google"}


async def test_same_name_still_merges_and_links_move(db: Database) -> None:
    keep = await _entity(db, "Samantha Reed", ["Sammy"])
    same_name = await _entity(db, "samantha  reed", ["Ms. Reed"])
    again = await _entity(db, "SAMANTHA REED", ["S. Reed"])
    await _entity(db, "Sam Altman")
    await _memory(db, "mem-1")
    await _memory(db, "mem-2")
    await db.link_memory_to_entity("mem-1", same_name)
    await db.link_memory_to_entity("mem-2", again)

    merged = await _worker(db)._entity_resolution_pass(USER)

    assert merged == 2
    names = await _names(db)
    assert set(names) == {"Samantha Reed", "Sam Altman"}
    assert json.loads(names["Samantha Reed"]) == ["Sammy", "Ms. Reed", "S. Reed"]
    cursor = await db.conn.execute("SELECT memory_id FROM memory_entities WHERE entity_id = ? ORDER BY memory_id", (keep,))
    assert [row[0] for row in await cursor.fetchall()] == ["mem-1", "mem-2"]
    # The server's own reader sees the aliases again.
    loaded = await db.get_entity(keep)
    assert loaded is not None and loaded.aliases == ["Sammy", "Ms. Reed", "S. Reed"]


async def test_entities_of_another_type_or_project_are_never_merged(db: Database) -> None:
    await _entity(db, "Mercury", kind="planet")
    await _entity(db, "Mercury", kind="company")
    await _entity(db, "Mercury", kind="planet", project="p2")

    assert await _worker(db)._entity_resolution_pass(USER) == 0


async def test_a_merge_into_already_damaged_aliases_leaves_valid_json(db: Database) -> None:
    keep = await _entity(db, "Samantha Reed")
    await _entity(db, "Samantha Reed", ["Ms. Reed"])
    await db.conn.execute("UPDATE entities SET aliases = ? WHERE id = ?", ('["Sammy"],["S. Reed"],[]', keep))
    await db.conn.commit()

    assert await _worker(db)._entity_resolution_pass(USER) == 1

    assert json.loads((await _names(db))["Samantha Reed"]) == ["Sammy", "S. Reed", "Ms. Reed"]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, []),
        ("", []),
        ("[]", []),
        ('["Sammy", "Ms. Reed"]', ["Sammy", "Ms. Reed"]),
        ('["Sammy"],["Ms. Reed"],[]', ["Sammy", "Ms. Reed"]),
        (',["Sammy"]', ["Sammy"]),
        ('["Sammy"],["sammy", " "],["Acme, Inc."]', ["Sammy", "Acme, Inc."]),
        ("Sammy, Ms. Reed", ["Sammy", "Ms. Reed"]),
        (["Sammy", ["Ms. Reed"]], ["Sammy", "Ms. Reed"]),
        ('{"not": "a list"}', []),
    ],
)
def test_aliases_are_read_from_every_stored_shape(raw: Any, expected: list[str]) -> None:
    assert parse_entity_aliases(raw) == expected


async def _damage(db: Database, entity_id: str, raw: str) -> None:
    await db.conn.execute("UPDATE entities SET aliases = ? WHERE id = ?", (raw, entity_id))
    await db.conn.commit()


JOHNS: dict[str, list[str]] = {"John": [], "John Smith": ["John"], "John Doe": ["John"]}


@pytest.mark.parametrize("order", list(permutations(JOHNS)), ids="-".join)
async def test_a_nickname_two_people_share_joins_nobody(db: Database, order: tuple[str, ...]) -> None:
    for name in order:
        await _entity(db, name, JOHNS[name])

    for _ in range(2):  # and the next run does not either
        assert await _worker(db)._entity_resolution_pass(USER) == 0
    assert set(await _names(db)) == set(JOHNS)


@pytest.mark.parametrize("order", list(permutations(["John Smith", "John Doe"])), ids="-".join)
async def test_sharing_an_alias_is_not_a_match(db: Database, order: tuple[str, ...]) -> None:
    for name in order:
        await _entity(db, name, ["John"])

    assert await _worker(db)._entity_resolution_pass(USER) == 0


@pytest.mark.parametrize("order", list(permutations(range(4))), ids=str)
async def test_a_merge_in_the_pass_does_not_settle_a_shared_nickname(db: Database, order: tuple[int, ...]) -> None:
    """The two "John Doe" rows merge; "John" is still both John Doe's and John Smith's."""
    rows: list[tuple[str, list[str]]] = [("John", []), ("John Smith", ["John"]), ("John Doe", ["John"]), ("john doe", [])]
    for i in order:
        await _entity(db, *rows[i])

    assert await _worker(db)._entity_resolution_pass(USER) == 1
    assert await _worker(db)._entity_resolution_pass(USER) == 0
    assert {name.casefold() for name in await _names(db)} == {"john", "john smith", "john doe"}


@pytest.mark.parametrize("order", list(permutations(range(3))), ids=str)
async def test_one_entity_does_not_link_two_others(db: Database, order: tuple[int, ...]) -> None:
    rows: list[tuple[str, list[str]]] = [("John Smith", ["John"]), ("John", ["John Doe"]), ("John Doe", [])]
    for i in order:
        await _entity(db, *rows[i])

    for _ in range(2):
        assert await _worker(db)._entity_resolution_pass(USER) == 0


@pytest.mark.parametrize(
    ("listed", "by", "kind"),
    [
        ("John", "John Smith", "person"),
        ("$59.99", "$54.99", "money"),
        ("April 1, 2025", "April 1, 2024", "date"),
        ("PR #37", "PR #50", "product"),
        ("Bank of Jamaica", "BOJ", "org"),  # right, but nothing in the data tells it from the others
    ],
)
@pytest.mark.parametrize("listed_first", [True, False])
async def test_an_alias_alone_never_merges(db: Database, listed: str, by: str, kind: str, listed_first: bool) -> None:
    rows: list[tuple[str, list[str]]] = [(listed, []), (by, [listed])]
    for name, aliases in rows if listed_first else rows[::-1]:
        await _entity(db, name, aliases, kind=kind)

    for _ in range(2):
        assert await _worker(db)._entity_resolution_pass(USER) == 0
    assert set(await _names(db)) == {listed, by}


@pytest.mark.parametrize("raw", ['["Sammy"],["S. Reed"],[]', "Sammy, S. Reed", '"Sammy"', '[["Sammy"]]'])
@pytest.mark.parametrize("damaged_first", [True, False])
async def test_aliases_from_a_damaged_row_never_cause_a_merge(db: Database, raw: str, damaged_first: bool) -> None:
    ids = {}
    for name in ("Samantha Reed", "Sammy") if damaged_first else ("Sammy", "Samantha Reed"):
        ids[name] = await _entity(db, name)
    await _damage(db, ids["Samantha Reed"], raw)

    assert await _worker(db)._entity_resolution_pass(USER) == 0
    assert (await _names(db))["Samantha Reed"] == raw  # the data is kept as it was


@pytest.mark.parametrize("damaged_first", [True, False])
async def test_rewriting_damaged_aliases_does_not_make_them_evidence(db: Database, damaged_first: bool) -> None:
    """An equal-name merge writes them as valid JSON; the next run must still not act on them."""
    first = await _entity(db, "Samantha Reed")
    second = await _entity(db, "Samantha Reed")
    await _entity(db, "Sammy")
    await _damage(db, first if damaged_first else second, '["Sammy"],["S. Reed"],[]')

    assert await _worker(db)._entity_resolution_pass(USER) == 1
    names = await _names(db)
    assert json.loads(names["Samantha Reed"]) == ["Sammy", "S. Reed"]
    assert await _worker(db)._entity_resolution_pass(USER) == 0
    assert set(await _names(db)) == {"Samantha Reed", "Sammy"}


async def test_the_merge_log_line_has_ids_and_no_names(db: Database) -> None:
    keep = await _entity(db, "Samantha Reed", ["Sammy"])
    gone = await _entity(db, "samantha reed")
    await _memory(db, "mem-1")
    await db.link_memory_to_entity("mem-1", gone)

    with capture_logs() as logs:
        assert await _worker(db)._entity_resolution_pass(USER) == 1

    line = next(entry for entry in logs if entry["event"] == "entities_merged")
    assert (line["keep"], line["delete"], line["reason"], line["memory_ids"]) == (keep, gone, "same_name", ["mem-1"])
    assert "sam" not in str(logs).casefold().replace("same_name", "") and "reed" not in str(logs).casefold()


@pytest.mark.parametrize("order", list(permutations(range(4))), ids=str)
async def test_one_pass_finishes_whatever_the_row_order(db: Database, order: tuple[int, ...]) -> None:
    rows: list[tuple[str, list[str]]] = [
        ("John Smith", ["John", "JS"]),
        ("john smith", ["John"]),
        ("JOHN SMITH", []),
        ("John  Smith", []),
    ]
    for i in order:
        await _entity(db, *rows[i])

    assert await _worker(db)._entity_resolution_pass(USER) == 3
    assert len(await _names(db)) == 1


@pytest.mark.parametrize("marked", [(True, False), (False, True), (True, True), (False, False)], ids=str)
async def test_the_unverified_mark_moves_to_the_kept_entity_and_stays(db: Database, marked: tuple[bool, bool]) -> None:
    """The stored form is fixed: the repair script writes the same mark."""
    ids = [await _entity(db, "Samantha Reed", ["Sammy"]), await _entity(db, "Samantha Reed", ["Ms. Reed"])]
    for entity_id, mark in zip(ids, marked, strict=True):
        attributes = {"description": "x"} | ({"aliases_unverified": True} if mark else {})
        await db.conn.execute("UPDATE entities SET attributes = ? WHERE id = ?", (json.dumps(attributes), entity_id))
    await db.conn.commit()

    assert await _worker(db)._entity_resolution_pass(USER) == 1
    # The server's own writes to the row keep it.
    await db.update_entity_aliases(ids[0], ["Sammy", "Ms. Reed", "Reed"])
    kept = await db.get_entity(ids[0])
    assert kept is not None
    await db.save_entity(kept, USER, "p1")

    kept = await db.get_entity(ids[0])
    assert kept is not None
    assert kept.attributes == {"description": "x"} | ({"aliases_unverified": True} if any(marked) else {})
    await _entity(db, "Sammy")
    assert await _worker(db)._entity_resolution_pass(USER) == 0
