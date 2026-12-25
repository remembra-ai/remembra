"""Adversarial checks of the sleep-time entity pass, written from its requirements.

A merge is permanent, so every case here goes through the public
``run_consolidation`` on a real SQLite database and is checked against a small
model written without reading how the pass decides. Each case also runs in every
row order (or a few, for the random groups), and twice, because the pass runs
again every few hours and the second run must find nothing left to do.
"""

from __future__ import annotations

import itertools
import json
import random
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import pytest

from remembra.config import Settings
from remembra.core.time import utcnow
from remembra.services.sleep_time import SleepTimeWorker
from remembra.storage.database import Database


@dataclass(frozen=True)
class Row:
    """One stored entity. ``raw`` replaces the JSON of ``aliases`` with a damaged value holding the same names."""

    name: str
    aliases: tuple[str, ...] = ()
    kind: str = "person"
    project: str = "p1"
    raw: str | None = None


Partition = set[frozenset[int]]
SETTINGS = Settings(openai_api_key="t")


def damaged(name: str, *aliases: str) -> Row:
    """A row as the old merge left it: one JSON list per alias, glued with commas."""
    return Row(name, aliases, raw=",".join(json.dumps([a]) for a in aliases) + ",[]")


def key(text: str) -> str:
    return " ".join(text.casefold().split())


@pytest.fixture()
async def db(tmp_path):
    database = Database(str(tmp_path / "adversarial.db"))
    await database.connect()
    await database.init_schema()
    await database.conn.execute("PRAGMA synchronous = OFF")  # speed only: no crash is simulated here
    yield database
    await database.close()


async def seed(db: Database, user: str, rows: Sequence[Row], order: Sequence[int]) -> None:
    """Store ``rows`` in ``order``; row i gets memory i and a 'knows' edge to row i + 1.

    Insert order, id and creation time all follow ``order``, so whichever of
    them the pass reads by, the order under test is the one it sees.
    """
    now = utcnow().isoformat()
    ids = {i: f"{user}-e{place:03d}" for place, i in enumerate(order)}
    async with db.transaction():
        for place, i in enumerate(order):
            row = rows[i]
            await db.conn.execute(
                "INSERT INTO entities (id, user_id, project_id, canonical_name, aliases, type, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    ids[i],
                    user,
                    row.project,
                    row.name,
                    row.raw if row.raw is not None else json.dumps(list(row.aliases)),
                    row.kind,
                    f"2026-01-01T00:{place // 60:02d}:{place % 60:02d}",
                    now,
                ),
            )
        for i, row in enumerate(rows):
            await db.conn.execute(
                "INSERT INTO memories (id, user_id, project_id, content, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                (f"{user}-m{i}", user, row.project, f"note {i}", now, now),
            )
            await db.conn.execute("INSERT INTO memory_entities (memory_id, entity_id) VALUES (?, ?)", (f"{user}-m{i}", ids[i]))
            target = (i + 1) % len(rows)
            if target != i:
                await db.conn.execute(
                    "INSERT INTO relationships (id, from_entity_id, to_entity_id, type, created_at, valid_from)"
                    " VALUES (?, ?, ?, 'knows', ?, ?)",
                    (f"{user}-r{i}", ids[i], ids[target], now, now),
                )


async def run_pass(db: Database, user: str) -> int:
    """One public pass by a fresh worker (a used one skips users with no new memories)."""
    service = SimpleNamespace(db=db, qdrant=None, embeddings=None, consolidator=None, entity_matcher=None)
    report = await SleepTimeWorker(settings=SETTINGS, memory_service=service).run_consolidation(user)
    assert report.errors == []
    assert report.memories_scanned > 0  # otherwise the entity pass did not run at all
    return report.entities_resolved


async def query(db: Database, sql: str, *params: Any) -> list[tuple[Any, ...]]:
    cursor = await db.conn.execute(sql, params)
    return [tuple(row) for row in await cursor.fetchall()]


async def snapshot(db: Database, user: str) -> list[list[tuple[Any, ...]]]:
    like = f"{user}-%"
    return [
        await query(db, "SELECT id, project_id, canonical_name, aliases, type FROM entities WHERE user_id = ? ORDER BY id", user),
        await query(db, "SELECT memory_id, entity_id FROM memory_entities WHERE memory_id LIKE ? ORDER BY 1, 2", like),
        await query(
            db,
            "SELECT id, from_entity_id, to_entity_id, type, valid_to, superseded_by FROM relationships"
            " WHERE id LIKE ? ORDER BY id",
            like,
        ),
    ]


async def check_state(db: Database, user: str, rows: Sequence[Row], before: list[Any]) -> Partition:
    """Check that nothing was lost or left dangling; return which rows ended up as one entity."""
    entities, links, edges = await snapshot(db, user)
    stored = {e[0]: e for e in entities}
    originals = {e[0]: e for e in before[0]}
    assert await query(db, "PRAGMA foreign_key_check") == []

    # Every memory is still linked to exactly one entity, and that one exists.
    assert len(links) == len(rows)
    home = {int(memory.rsplit("-m", 1)[1]): entity for memory, entity in links}
    assert set(home) == set(range(len(rows)))
    assert set(home.values()) == set(stored)

    # Every relationship is still there and follows its two ends. One that now
    # points from an entity to itself is closed, not live.
    assert len(edges) == len(before[2])
    for edge_id, source, target, _, valid_to, superseded_by in edges:
        i = int(edge_id.rsplit("-r", 1)[1])
        assert (source, target) == (home[i], home[(i + 1) % len(rows)])
        if source == target:
            assert valid_to is not None
        if valid_to is None:
            assert superseded_by is None
    live = [(e[1], e[2], e[3]) for e in edges if e[4] is None]
    assert len(live) == len(set(live))
    assert set(live) == {(e[1], e[2], e[3]) for e in edges if e[1] != e[2]}

    groups: dict[str, set[int]] = {}
    for i, entity in home.items():
        groups.setdefault(entity, set()).add(i)
    for entity, members in groups.items():
        _, project, name, raw, kind = stored[entity]
        assert {(rows[i].project, rows[i].kind) for i in members} == {(project, kind)}
        assert name in {rows[i].name for i in members}
        if len(members) == 1:
            (only,) = members
            if rows[only].raw is None:
                assert stored[entity] == originals[entity]  # an unmerged healthy row is left alone
            else:
                for alias in rows[only].aliases:
                    assert alias in raw or json.dumps(alias)[1:-1] in raw
            continue
        aliases = json.loads(raw)
        assert isinstance(aliases, list) and all(isinstance(a, str) and a.strip() for a in aliases)
        assert len({key(a) for a in aliases}) == len(aliases)
        wanted = {key(t) for i in members for t in (rows[i].name, *rows[i].aliases) if t.strip()}
        assert {key(name)} | {key(a) for a in aliases} == wanted
    return {frozenset(members) for members in groups.values()}


_users = itertools.count()


async def settle(db: Database, rows: Sequence[Row], order: Sequence[int]) -> Partition:
    """Seed, run the pass, check everything, run it again and check that nothing moved."""
    user = f"u{next(_users)}"
    await seed(db, user, rows, order)
    before = await snapshot(db, user)
    await run_pass(db, user)
    partition = await check_state(db, user, rows, before)
    after = await snapshot(db, user)
    await run_pass(db, user)
    assert await snapshot(db, user) == after, f"a second pass changed more: {[rows[i] for i in order]}"
    return partition


async def assert_groups(db: Database, rows: Sequence[Row], expected: Iterable[Iterable[int]]) -> None:
    """In every row order, the rows in each ``expected`` group become one entity and all others stay apart."""
    want = {frozenset(g) for g in expected}
    want |= {frozenset({i}) for i in range(len(rows)) if not any(i in g for g in want)}
    for order in itertools.permutations(range(len(rows))):
        got = await settle(db, rows, order)
        assert got == want, f"order {[rows[i] for i in order]}"


# ---------------------------------------------------------------------------
# What must merge, and what must not
# ---------------------------------------------------------------------------

CASES: dict[str, tuple[list[Row], list[set[int]]]] = {
    # Merges
    "equal name, other case": ([Row("Samantha Reed", ("Sammy",)), Row("SAMANTHA REED", ("Ms. Reed",))], [{0, 1}]),
    "three equal names": ([Row("Acme"), Row("ACME", ("Acme Inc",)), Row("acme", ("Acme Co",))], [{0, 1, 2}]),
    "one listed alias": ([Row("Samantha Reed", ("Sammy",)), Row("Sammy", ("S. Reed",)), Row("Sam Altman")], [{0, 1}]),
    "alias in another case": ([Row("Samantha Reed", ("SAMMY",)), Row("sammy")], [{0, 1}]),
    "swapped aliases": ([Row("Robert", ("Bob",)), Row("Bob", ("Robert",))], [{0, 1}]),
    "sharp s": ([Row("Straße"), Row("STRASSE")], [{0, 1}]),
    "accents, other case": ([Row("Élodie Brûlé"), Row("ÉLODIE BRÛLÉ", ("Lolo 🌺",))], [{0, 1}]),
    "Greek final sigma": ([Row("Σίσυφος", ("Σ",)), Row("ΣΊΣΥΦΟΣ")], [{0, 1}]),
    "Japanese alias": ([Row("山田太郎", ("タロウ",)), Row("タロウ")], [{0, 1}]),
    "alias holding JSON punctuation": ([Row('Bo "The, Man" [x]', ("Bo\\",)), Row("Bo\\", ('],["Al"',))], [{0, 1}]),
    # Never merges
    "names inside names": ([Row("Sam"), Row("Samantha Reed"), Row("Sam Altman"), Row("Sam A")], []),
    "alias inside a name": ([Row("Google", ("Goog",)), Row("Go"), Row("Goo"), Row("Googler")], []),
    "one word of a comma alias": ([Row("Acme Holdings", ("Acme, Inc.",)), Row("Acme"), Row("Inc.")], []),
    "accents are not case": ([Row("José"), Row("Jose"), Row("Josè")], []),
    "one shared alias, no such entity": ([Row("Chris Lee", ("CL",)), Row("Cara Long", ("CL",))], []),
    "alias claimed by two": ([Row("Samantha Reed", ("Sam",)), Row("Sam Altman", ("Sam",)), Row("Sam")], []),
    "claimed twice, other case": ([Row("Samantha Reed", ("SAM",)), Row("Sam Altman", ("sam",)), Row("Sam")], []),
    "claimed by three": ([Row("A", ("X",)), Row("B", ("X",)), Row("C", ("X",)), Row("X")], []),
    "own name as alias": ([Row("Ann", ("Ann", "ANN")), Row("Bea", ("Bea",))], []),
    "blank aliases": ([Row("Ann", ("", "  ", "\t")), Row("Bea", ("", " ")), Row("Cat", ("\n",))], []),
    "another type": ([Row("Mercury"), Row("Mercury", kind="planet"), Row("Hg", ("Mercury",), kind="metal")], []),
    "another project": ([Row("Acme"), Row("Acme", project="p2"), Row("Zed", ("Acme",), project="p3")], []),
    # Both at once
    "own name listed by two equal names": ([Row("Ann", ("Ann",)), Row("ann", ("ANN",)), Row("Bea")], [{0, 1}]),
    "blank aliases around a merge": ([Row("Ann", ("", "Annie", " ")), Row("Annie", (" ", "Nan")), Row("Bea", ("",))], [{0, 1}]),
    "projects merge separately": (
        [Row("Ann", ("Annie",)), Row("Annie"), Row("Ann", ("Annie",), project="p2"), Row("Annie", project="p2")],
        [{0, 1}, {2, 3}],
    ),
}


@pytest.mark.parametrize("case", CASES)
async def test_groups_in_every_row_order(db: Database, case: str) -> None:
    rows, expected = CASES[case]
    await assert_groups(db, rows, expected)


# The requirements do not say whether a chain is one entity or unclear. Either is
# accepted, as long as it is the same in every row order and the next pass agrees.
LINKED: dict[str, list[Row]] = {
    "chain": [Row("A", ("B",)), Row("B", ("C",)), Row("C")],
    "chain of four": [Row("A", ("B",)), Row("B", ("C",)), Row("C", ("D",)), Row("D")],
    "ring": [Row("A", ("B",)), Row("B", ("C",)), Row("C", ("A",))],
    "one entity lists two others": [Row("A", ("B", "C")), Row("B"), Row("C")],
    "equal names, one lists a third": [Row("Sam", ("Sammy",)), Row("sam"), Row("Sammy")],
    "equal names, both list a third": [Row("Sam", ("Sammy",)), Row("sam", ("Sammy",)), Row("Sammy")],
    "equal names listed by a third": [Row("Sam"), Row("sam"), Row("Samantha Reed", ("Sam",))],
}


@pytest.mark.parametrize("case", LINKED)
async def test_linked_groups_end_the_same_in_every_row_order(db: Database, case: str) -> None:
    rows = LINKED[case]
    limit = allowed(rows)
    results = {frozenset(await settle(db, rows, order)) for order in itertools.permutations(range(len(rows)))}
    assert len(results) == 1, "row order decided the result"
    assert all(any(group <= most for most in limit) for group in results.pop())


async def test_blank_names_are_not_an_equal_name(db: Database) -> None:
    await assert_groups(db, [Row(""), Row("  "), Row("", ("Al",)), Row("Ann", ("",))], [])


async def test_the_reported_count_is_the_number_of_entities_removed(db: Database) -> None:
    rows = [Row("Acme"), Row("ACME"), Row("acme", ("Acme Co",)), Row("Zed")]
    for n, order in enumerate(itertools.permutations(range(4))):
        await seed(db, f"count{n}", rows, order)
        assert await run_pass(db, f"count{n}") == 2
        assert await run_pass(db, f"count{n}") == 0


# ---------------------------------------------------------------------------
# A merge must not turn into evidence for another one, in this pass or the next
# ---------------------------------------------------------------------------


async def test_a_claimed_twice_name_is_not_used_after_its_holder_merged(db: Database) -> None:
    # "Bob" is claimed by Robert and by Bobby, so Bobby never joins, even though
    # Bob's own alias "Robert" is a good match and may merge those two.
    rows = [Row("Robert", ("Bob",)), Row("Bob", ("Robert",)), Row("Bobby", ("Bob",))]
    for order in itertools.permutations(range(3)):
        for group in await settle(db, rows, order):
            assert 2 not in group or len(group) == 1


async def test_two_claimants_that_merge_do_not_make_their_shared_alias_usable(db: Database) -> None:
    # "X" is claimed by A and by B. A lists B, so those two may merge; that must
    # not leave a single claimant whose alias then takes X.
    rows = [Row("A", ("B", "X")), Row("B", ("X",)), Row("X")]
    for order in itertools.permutations(range(3)):
        assert frozenset({2}) in await settle(db, rows, order)


# ---------------------------------------------------------------------------
# Damaged alias values
# ---------------------------------------------------------------------------

DAMAGED: dict[str, Row] = {
    "glued lists": damaged("Samantha Reed", "Sammy", "Ms. Reed"),
    "leading comma": Row("Samantha Reed", ("Sammy",), raw=',["Sammy"]'),
    "glued without comma": Row("Samantha Reed", ("Sammy", "S. Reed"), raw='["Sammy"]["S. Reed"]'),
    "cut off": Row("Samantha Reed", ("Sammy",), raw='["Sammy", "Ms. Re'),
    "plain text": Row("Samantha Reed", ("Sammy",), raw="Sammy"),
    "plain list": Row("Samantha Reed", ("Sammy", "Ms. Reed"), raw="Sammy, Ms. Reed"),
    "single quotes": Row("Samantha Reed", ("Sammy",), raw="['Sammy']"),
}


@pytest.mark.parametrize("shape", DAMAGED)
async def test_a_damaged_alias_never_merges(db: Database, shape: str) -> None:
    await assert_groups(db, [DAMAGED[shape], Row("Sammy"), Row("Ms. Reed")], [])


@pytest.mark.parametrize("shape", ["glued lists", "leading comma", "plain list"])
async def test_an_equal_name_merge_does_not_make_damaged_aliases_evidence(db: Database, shape: str) -> None:
    # The two Samantha Reeds may merge. Sammy's only link to them is the damaged
    # value, so Sammy stays apart in this pass and in the next one.
    rows = [DAMAGED[shape], Row("samantha reed", ("Mrs. R",)), Row("Sammy")]
    for order in itertools.permutations(range(3)):
        assert frozenset({2}) in await settle(db, rows, order)


async def test_equal_names_keep_every_name_from_a_damaged_row(db: Database) -> None:
    # Nobody else is called Sammy or Zoë here, so nothing stops this merge.
    await assert_groups(db, [damaged("Samantha Reed", "Sammy", "Zoë, Inc."), Row("samantha reed", ("Mrs. R",))], [{0, 1}])


# ---------------------------------------------------------------------------
# Other users, shared links
# ---------------------------------------------------------------------------


async def test_another_user_or_project_is_never_touched_and_never_counts(db: Database) -> None:
    mine = [Row("Samantha Reed", ("Sammy",)), Row("Sammy"), Row("Sam Altman", ("Sammy",), project="p2")]
    theirs = [Row("Samantha Reed"), Row("Zed", ("Sammy",)), Row("Sammy", ("Samantha Reed",))]
    await seed(db, "them", theirs, [2, 0, 1])
    before = await snapshot(db, "them")
    # Their claim on "Sammy", and p2's, do not make p1's ambiguous.
    await assert_groups(db, mine, [{0, 1}])
    assert await snapshot(db, "them") == before


async def test_shared_memories_and_edges_between_merged_entities(db: Database) -> None:
    now = utcnow().isoformat()
    rows = [Row("Robert", ("Bob",)), Row("Bob"), Row("Acme", kind="company")]
    for n, order in enumerate(itertools.permutations(range(3))):
        user = f"shared{n}"
        await seed(db, user, rows, order)
        ids = {i: f"{user}-e{place:03d}" for place, i in enumerate(order)}
        await db.conn.execute("INSERT INTO memory_entities (memory_id, entity_id) VALUES (?, ?)", (f"{user}-m0", ids[1]))
        extra = [("a", 0, 2, None), ("b", 1, 2, None), ("c", 1, 0, None), ("d", 1, 2, "2026-02-01T00:00:00")]
        for name, source, target, ended in extra:
            await db.conn.execute(
                "INSERT INTO relationships (id, from_entity_id, to_entity_id, type, created_at, valid_from, valid_to)"
                " VALUES (?, ?, ?, 'works_at', ?, ?, ?)",
                (f"{user}-x{name}", ids[source], ids[target], now, now, ended),
            )
        await db.conn.commit()

        assert await run_pass(db, user) == 1

        entities, links, edges = await snapshot(db, user)
        (kept,) = [e[0] for e in entities if e[4] == "person"]
        assert links == [(f"{user}-m0", kept), (f"{user}-m1", kept), (f"{user}-m2", ids[2])]
        assert await query(db, "PRAGMA foreign_key_check") == []
        by_id = {e[0].rsplit("-", 1)[1]: e[1:] for e in edges}
        assert len(by_id) == 7  # history is closed, never deleted
        assert all(by_id[x][:2] == (kept, ids[2]) for x in ("xa", "xb", "xd"))
        assert sorted(by_id[x][3] is None for x in ("xa", "xb")) == [False, True]
        assert by_id["xd"][3:] == ("2026-02-01T00:00:00", None)
        assert by_id["xc"][:2] == (kept, kept) and by_id["xc"][3] is not None
        assert await run_pass(db, user) == 0
        assert await snapshot(db, user) == [entities, links, edges]


# ---------------------------------------------------------------------------
# Random groups against a model
# ---------------------------------------------------------------------------


def allowed(rows: Sequence[Row]) -> Partition:
    """The most that may merge, judged only on the rows as they were before the pass.

    Equal names in one project and type are one claimant. A name joins the
    claimant that lists it only when exactly one other claimant does.
    """
    group = {i: (r.project, r.kind, key(r.name)) for i, r in enumerate(rows)}
    parent = {g: g for g in group.values()}

    def find(g: tuple[str, str, str]) -> tuple[str, str, str]:
        while parent[g] != g:
            g = parent[g]
        return g

    for held in list(parent):
        listing = {
            group[i]
            for i, r in enumerate(rows)
            if r.raw is None and group[i][:2] == held[:2] and group[i] != held and held[2] in map(key, r.aliases)
        }
        if len(listing) == 1:
            parent[find(held)] = find(listing.pop())
    merged: dict[Any, set[int]] = {}
    for i, g in group.items():
        merged.setdefault(find(g), set()).add(i)
    return {frozenset(m) for m in merged.values()}


async def test_random_groups_never_merge_more_than_the_model_allows(db: Database) -> None:
    rng = random.Random(20261225)
    names = ["Al", "AL", "Bo", "bo", "Cy", "Di", "Éa", "éa"]
    merges = 0
    for _ in range(100):
        rows = []
        for _ in range(rng.randint(2, 6)):
            name = rng.choice(names)
            aliases = tuple(rng.sample([*names, "", "Al Bo", "Zed"], rng.choice([0, 0, 1, 1, 2])))
            project = rng.choice(["p1", "p1", "p1", "p2"])
            if aliases and all(aliases) and rng.random() < 0.15:
                rows.append(Row(name, aliases, project=project, raw=damaged(name, *aliases).raw))
            else:
                rows.append(Row(name, aliases, project=project))
        limit = allowed(rows)
        seen: list[Partition] = []
        for _ in range(3):
            order = rng.sample(range(len(rows)), len(rows))
            got = await settle(db, rows, order)
            assert all(any(g <= most for most in limit) for g in got), f"merged too much: {[rows[i] for i in order]}"
            seen.append(got)
            merges += len(rows) - len(got)
        assert seen[0] == seen[1] == seen[2], f"row order decided the result: {rows}"
    assert merges > 100  # a pass that merges nothing would not test anything


async def test_more_merges_than_one_pass_does_end_in_the_same_place(db: Database) -> None:
    # A pass may stop at a work limit; later passes finish it and still merge only real pairs.
    rows = [r for n in range(120) for r in (Row(f"Name {n}", (f"Nick {n}",)), Row(f"Nick {n}"))]
    order = random.Random(7).sample(range(len(rows)), len(rows))
    await seed(db, "many", rows, order)
    before = await snapshot(db, "many")
    for _ in range(10):
        if await run_pass(db, "many") == 0:
            break
    assert await run_pass(db, "many") == 0
    assert await check_state(db, "many", rows, before) == {frozenset({2 * n, 2 * n + 1}) for n in range(120)}
