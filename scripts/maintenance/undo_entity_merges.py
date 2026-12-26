#!/usr/bin/env python3
"""Split entities that the sleep-time pass merged by mistake, keeping everything stored since.

Needs two things from the time of the merge:

  --backup  a copy of the database from BEFORE the merges
  --merges  the "entities_merged" log lines, one JSON object per line, for ALL
            merges since that backup (not only the wrong ones: the right ones say
            which links must stay on the kept entity)

For each chosen merge (named by the id of the entity it deleted):

  entity         the deleted row comes back from the backup, under its old id
  memory links   the ones it had move back; the kept entity keeps its own
  relationships  the ends that pointed at it point at it again; ones the merge
                 closed as duplicates reopen, unless they still are duplicates
  aliases        names the kept entity took over from it are removed there

Not undone: a memory or relationship stored AFTER the merge stays on the entity it
was stored with, and the kept entity keeps its "aliases_unverified" mark.

SAFE BY DEFAULT. Without --apply the database is opened read-only and the output
says what would change: ids and counts, never names. --apply needs --safety-copy,
a new file that first receives a full copy of the database (private: owner-only),
and makes every change in one transaction, or none. A merge that was already
undone, or whose kept entity is gone, is reported and skipped, so running it twice
is harmless. The API may keep running; switch the sleep-time pass off first.

Usage
  python scripts/maintenance/undo_entity_merges.py --db /data/remembra.db --backup before.db \\
      --merges merges.jsonl --ids-file wrong.txt                                        # dry run
  ... --apply --safety-copy /data/backups/before-undo.db
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from remembra.services.sleep_time import parse_entity_aliases

BUSY_TIMEOUT_SECONDS = 30
# A merge stamps the relationships it closes just before it writes its log line.
CLOSED_BEFORE_LOG = timedelta(seconds=30)

Row = dict[str, Any]


def connect(path: str, *, write: bool = False) -> sqlite3.Connection:
    file = Path(path).resolve()
    if not file.is_file():
        raise SystemExit(f"database not found: {path}")
    # isolation_level=None: the only transaction is the explicit one in main().
    uri = f"{file.as_uri()}?mode={'rw' if write else 'ro'}"
    conn = sqlite3.connect(uri, uri=True, timeout=BUSY_TIMEOUT_SECONDS, isolation_level=None)
    conn.row_factory = sqlite3.Row
    return conn


def one(conn: sqlite3.Connection, sql: str, *params: Any) -> Row | None:
    row = conn.execute(sql, params).fetchone()
    return dict(row) if row else None


def entity(conn: sqlite3.Connection, entity_id: str) -> Row | None:
    return one(conn, "SELECT * FROM entities WHERE id = ?", entity_id)


def edge(conn: sqlite3.Connection, edge_id: str) -> Row | None:
    return one(conn, "SELECT * FROM relationships WHERE id = ?", edge_id)


def when(value: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


def key(name: str) -> str:
    return " ".join(name.casefold().split())


def names_of(row: Row) -> list[str]:
    return [row["canonical_name"], *parse_entity_aliases(row["aliases"])]


def triple(row: Row) -> tuple[str, str, str]:
    return row["from_entity_id"], row["to_entity_id"], row["type"]


def read_merges(path: str) -> list[Row]:
    merges = []
    for number, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
            if row["event"] != "entities_merged":
                continue
            complete = (len(row["memory_ids"]), len(row["relationship_ids"])) == (row["memories"], row["relationships"])
            usable = isinstance(row["keep"], str) and isinstance(row["delete"], str) and when(row["timestamp"]) is not None
        except (ValueError, KeyError, TypeError):
            raise SystemExit(f"{path}: line {number} is not an entities_merged log line") from None
        if not usable:
            raise SystemExit(f"{path}: line {number} is not an entities_merged log line")
        merges.append({**row, "complete": complete})
    return merges


def undo(live: sqlite3.Connection, backup: sqlite3.Connection, merges: list[Row], wanted: set[str]) -> tuple[Row, list[Any]]:
    """(report, statements). Reads only; the statements are for one transaction."""
    known = {m["delete"] for m in merges}
    skipped: dict[str, str] = {i: "not in the merge log" for i in sorted(wanted - known)}
    chosen: list[Row] = []
    restored: dict[str, Row] = {}
    for m in merges:
        if m["delete"] not in wanted:
            continue
        old, keep = entity(backup, m["delete"]), entity(live, m["keep"])
        if entity(live, m["delete"]):
            skipped[m["delete"]] = "already there"
        elif old is None or entity(backup, m["keep"]) is None:
            skipped[m["delete"]] = "one of the two is not in the backup"
        elif keep is None:
            skipped[m["delete"]] = "the kept entity is gone"
        elif not m["complete"]:
            skipped[m["delete"]] = "the log line does not list every id"
        elif (old["user_id"], old["project_id"]) != (keep["user_id"], keep["project_id"]):
            skipped[m["delete"]] = "the kept entity belongs to another account or project now"
        else:
            chosen.append(m)
            restored[m["delete"]] = old

    # Entities whose merge stays, by the entity that took them in.
    staying: dict[str, list[Row]] = {}
    for m in merges:
        if m["delete"] not in restored and entity(live, m["delete"]) is None:
            staying.setdefault(m["keep"], []).append(m)

    sql: list[Any] = []
    report: Row = {"entities": len(chosen), "memory_links": 0, "relationships_moved": 0, "relationships_reopened": 0}
    report["aliases_removed"] = 0

    # 1. The entity rows. Themes are renumbered on every run, so the old number means nothing now.
    columns = {r["name"] for r in live.execute("PRAGMA table_info(entities)")}
    for old in restored.values():
        row = {c: v for c, v in old.items() if c in columns and c != "community_id"}
        marks = ", ".join("?" * len(row))
        sql.append((f"INSERT INTO entities ({', '.join(row)}) VALUES ({marks})", tuple(row.values())))

    # 2. Memory links.
    link = "SELECT * FROM memory_entities WHERE memory_id = ? AND entity_id = ?"
    for m in chosen:
        still_kept = {memory for s in staying.get(m["keep"], []) for memory in s["memory_ids"]}
        for memory in m["memory_ids"]:
            before = one(backup, link, memory, m["delete"])
            if before is None or one(live, "SELECT id FROM memories WHERE id = ?", memory) is None:
                continue  # stored after the backup, or deleted since
            sql.append(
                (
                    "INSERT OR IGNORE INTO memory_entities (memory_id, entity_id, confidence) VALUES (?, ?, ?)",
                    (memory, m["delete"], before["confidence"]),
                )
            )
            if memory not in still_kept and one(backup, link, memory, m["keep"]) is None:
                sql.append(("DELETE FROM memory_entities WHERE memory_id = ? AND entity_id = ?", (memory, m["keep"])))
            report["memory_links"] += 1

    # 3. Relationships: every one that touches a kept entity now, worked out in memory first.
    kept_by = {m["delete"]: m["keep"] for m in chosen}
    now_rows: dict[str, Row] = {}
    for keep in dict.fromkeys(kept_by.values()):
        for r in live.execute("SELECT * FROM relationships WHERE from_entity_id = ? OR to_entity_id = ?", (keep, keep)):
            now_rows[r["id"]] = dict(r)
    new_rows = {i: dict(r) for i, r in now_rows.items()}
    old_rows = {i: old for i in now_rows if (old := edge(backup, i))}
    for i, row in new_rows.items():
        for end in ("from_entity_id", "to_entity_id"):
            was = old_rows.get(i, {}).get(end)
            if was in kept_by and row[end] == kept_by[was]:
                row[end] = was

    def closed_by_a_merge(i: str) -> bool:
        row, closed = now_rows[i], when(now_rows[i]["valid_to"])
        if i not in old_rows or old_rows[i]["valid_to"] is not None or closed is None:
            return False
        ends = {row["from_entity_id"], row["to_entity_id"]}
        return any(
            m["keep"] in ends and timedelta(0) <= when(m["timestamp"]) - closed <= CLOSED_BEFORE_LOG  # type: ignore[operator]
            for m in merges
        )

    open_now = {triple(r): i for i, r in new_rows.items() if r["valid_to"] is None}
    candidates = [i for i in new_rows if closed_by_a_merge(i)]
    # Newest first, the one a merge would have kept.
    candidates.sort(key=lambda i: (old_rows[i]["valid_from"] or "", old_rows[i]["created_at"], i), reverse=True)
    for i in candidates:
        row = new_rows[i]
        if row["from_entity_id"] == row["to_entity_id"]:
            if old_rows[i]["from_entity_id"] != old_rows[i]["to_entity_id"]:
                continue  # joins two entities that stay merged
        if triple(row) in open_now:
            row["superseded_by"] = open_now[triple(row)]
            continue
        row["valid_to"], row["superseded_by"] = None, old_rows[i]["superseded_by"]
        open_now[triple(row)] = i
        report["relationships_reopened"] += 1
    changed = ("from_entity_id", "to_entity_id", "valid_to", "superseded_by")
    for i, row in new_rows.items():
        if row != now_rows[i]:
            sql.append(
                (
                    f"UPDATE relationships SET {', '.join(f'{c} = ?' for c in changed)} WHERE id = ?",
                    (*(row[c] for c in changed), i),
                )
            )
        report["relationships_moved"] += triple(row) != triple(now_rows[i])

    # 4. Aliases the kept entity took over.
    for keep in dict.fromkeys(kept_by.values()):
        current, before = entity(live, keep), entity(backup, keep)
        assert current is not None and before is not None
        own = {key(n) for n in names_of(before)}
        for s in staying.get(keep, []):
            own |= {key(n) for n in names_of(entity(backup, s["delete"]) or {"canonical_name": "", "aliases": None})}
        taken = {key(n) for d, k in kept_by.items() if k == keep for n in names_of(restored[d])} - own
        aliases = parse_entity_aliases(current["aliases"])
        left = [a for a in aliases if key(a) not in taken]
        if left != aliases:
            report["aliases_removed"] += len(aliases) - len(left)
            sql.append(("UPDATE entities SET aliases = ? WHERE id = ?", (json.dumps(left), keep)))

    return {**report, "ids": list(restored), "skipped": skipped}, sql


def safety_copy(conn: sqlite3.Connection, target: str) -> None:
    try:
        os.close(os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        copy = sqlite3.connect(target)
        try:
            conn.backup(copy)
            check = copy.execute("PRAGMA quick_check").fetchone()[0]
        finally:
            copy.close()
    except (OSError, sqlite3.Error) as exc:
        raise SystemExit(f"cannot write the safety copy {target}: {exc}; nothing was changed") from None
    if check != "ok":
        raise SystemExit(f"the safety copy {target} is damaged; nothing was changed")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--db", required=True)
    parser.add_argument("--backup", required=True, help="copy of the database from before the merges")
    parser.add_argument("--merges", required=True, help="file with every entities_merged log line since the backup")
    parser.add_argument("--ids-file", required=True, help="ids of the deleted entities to bring back, one per line")
    parser.add_argument("--apply", action="store_true", help="write the changes (default: dry run)")
    parser.add_argument("--safety-copy", help="new file for a full copy of the database, needed with --apply")
    args = parser.parse_args(argv)
    if args.apply and not args.safety_copy:
        parser.error("--apply needs --safety-copy")

    wanted = {line.strip() for line in Path(args.ids_file).read_text(encoding="utf-8").splitlines() if line.strip()}
    merges = read_merges(args.merges)
    backup = connect(args.backup)
    live = connect(args.db, write=args.apply)
    try:
        if args.apply:
            safety_copy(live, args.safety_copy)
            live.execute("PRAGMA foreign_keys = ON")
            live.execute("BEGIN IMMEDIATE")  # nothing changes between reading and writing
        try:
            report, statements = undo(live, backup, merges, wanted)
            if args.apply:
                for statement, params in statements:
                    live.execute(statement, params)
                live.execute("COMMIT")
        except BaseException:
            if live.in_transaction:
                live.execute("ROLLBACK")
            raise
    except sqlite3.Error as exc:
        raise SystemExit(f"database error: {exc}; nothing was changed") from None
    finally:
        live.close()
        backup.close()
    print(json.dumps({"applied": args.apply, **report}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
