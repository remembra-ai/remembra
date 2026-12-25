#!/usr/bin/env python3
"""Repair ``entities.aliases`` values that are not a JSON array.

Before the fix in ``services/sleep_time.py`` an entity merge joined two JSON
arrays with a comma (``["A"],["B"],[]``). That is not valid JSON, so the server
read the entity's aliases as empty. This job rewrites each such value as one
JSON array holding the same names (order kept, blanks and repeats dropped).

REVIEW FIRST. Some damaged rows come from wrong merges ("Sam" merged into "Sam
Altman"). Their aliases are ignored today; repairing the row makes them live
again, so --apply takes only ids that someone checked. Each repaired row also
gets the sleep-time pass's own mark (``aliases_unverified`` in ``attributes``),
so its aliases never justify a later automatic merge. It cannot undo a merge: an
entity that a merge deleted stays deleted.

SAFE BY DEFAULT. Without ``--apply`` the database is opened read-only. The
output has counts and entity ids only; names and aliases are private and are
printed only with ``--show-values``.

  to_repair     joined arrays, a plain comma-separated list, a lone JSON string
                or JSON null
  needs_review  anything else that is not a JSON array (cut-off JSON, objects,
                numbers), or a damaged row whose attributes are not a JSON
                object; reported, never written
  untouched     valid JSON arrays, NULL and empty values

Usage
  python scripts/maintenance/repair_entity_aliases.py --db /data/remembra.db                  # dry run
  python scripts/maintenance/repair_entity_aliases.py --db ... --show-values                  # private: names too
  python scripts/maintenance/repair_entity_aliases.py --db ... --ids-file ok.txt --apply      # only reviewed ids

Undo
  --apply first writes the old values to an owner-only (0600) file, by default
  next to the database, and prints its path as "backup". It holds private
  names: delete it once it is no longer needed. To put the old values back:

  python scripts/maintenance/repair_entity_aliases.py --db ... --restore BACKUP               # dry run
  python scripts/maintenance/repair_entity_aliases.py --db ... --restore BACKUP --apply

The API may keep running. A row is written only if its aliases and attributes
still equal what this script read (or, for --restore, what it wrote); other rows
are left alone and listed under "skipped_changed".
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NamedTuple

from remembra.services.sleep_time import UNVERIFIED_ALIASES, parse_entity_aliases

BUSY_TIMEOUT_SECONDS = 30


class Change(NamedTuple):
    """Set one row to the new values, but only while it still holds the old ones."""

    entity_id: str
    old_aliases: str
    old_attributes: str | None
    new_aliases: str
    new_attributes: str | None


def connect(db_path: str, *, write: bool) -> sqlite3.Connection:
    path = Path(db_path).resolve()
    if not path.is_file():
        raise SystemExit(f"database not found: {db_path}")
    uri = f"{path.as_uri()}?mode={'rw' if write else 'ro'}"
    # isolation_level=None: the only transaction is the explicit one in write_changes().
    return sqlite3.connect(uri, uri=True, timeout=BUSY_TIMEOUT_SECONDS, isolation_level=None)


def _is_joined_arrays(text: str) -> bool:
    """True for JSON arrays of strings in a row, separated by commas or spaces only."""
    decoder = json.JSONDecoder()
    pos = 0
    while pos < len(text):
        if text[pos] in ", \t\r\n":
            pos += 1
            continue
        try:
            value, pos = decoder.raw_decode(text, pos)
        except ValueError:
            return False
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            return False
    return True


def repaired(raw: Any) -> str | None:
    """The JSON array to store for a damaged value, or None when a person has to look at it."""
    if not isinstance(raw, str):
        return None
    try:
        readable = isinstance(json.loads(raw), str | type(None))
    except ValueError:
        # Plain text is only a list of names if it holds no JSON punctuation;
        # otherwise it is cut-off JSON and splitting it would invent aliases.
        readable = _is_joined_arrays(raw) or not any(char in raw for char in '[]{}"')
    return json.dumps(parse_entity_aliases(raw)) if readable else None


def marked(raw: Any) -> str | None:
    """The attributes with the unverified mark added, or None when other data in them would be lost."""
    try:
        value = json.loads(raw) if raw else None
    except ValueError:
        return None
    if value is not None and not isinstance(value, dict):
        return None
    return json.dumps({**(value or {}), UNVERIFIED_ALIASES: True})


def plan(conn: sqlite3.Connection) -> tuple[list[Change], list[str]]:
    """(changes for damaged rows, ids of rows that need a person). Read-only."""
    changes: list[Change] = []
    review: list[str] = []
    rows = conn.execute("SELECT id, aliases, attributes FROM entities WHERE aliases IS NOT NULL ORDER BY id").fetchall()
    for entity_id, raw, attributes in rows:
        if isinstance(raw, str):
            if not raw.strip():
                continue
            try:
                if isinstance(json.loads(raw), list):
                    continue
            except ValueError:
                pass
        new_aliases, new_attributes = repaired(raw), marked(attributes)
        if new_aliases is None or new_attributes is None:
            review.append(entity_id)
        else:
            changes.append(Change(entity_id, raw, attributes, new_aliases, new_attributes))
    return changes, review


def write_backup(path: Path, changes: list[Change]) -> None:
    """Save old and new values, readable by the owner only. Never overwrites a file."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump([change._asdict() for change in changes], handle, indent=2)
        handle.flush()
        os.fsync(handle.fileno())


def read_backup(path: str) -> list[Change]:
    """The changes that undo a repair: old and new swapped."""
    try:
        rows = json.loads(Path(path).read_text(encoding="utf-8"))
        return [
            Change(row["entity_id"], row["new_aliases"], row["new_attributes"], row["old_aliases"], row["old_attributes"])
            for row in rows
        ]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise SystemExit(f"cannot read backup file {path}: {type(exc).__name__}") from None


def write_changes(conn: sqlite3.Connection, changes: list[Change]) -> list[str]:
    """Write all changes in one short transaction; return ids skipped because the row changed."""
    skipped: list[str] = []
    conn.execute("BEGIN IMMEDIATE")
    try:
        for change in changes:
            cursor = conn.execute(
                "UPDATE entities SET aliases = ?, attributes = ? WHERE id = ? AND aliases = ? AND attributes IS ?",
                (change.new_aliases, change.new_attributes, change.entity_id, change.old_aliases, change.old_attributes),
            )
            if cursor.rowcount == 0:
                skipped.append(change.entity_id)
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return skipped


def read_ids(ids: str | None, ids_file: str | None) -> set[str] | None:
    """The reviewed ids, or None when no limit was asked for. An empty list is an error, never "all"."""
    if ids is None and ids_file is None:
        return None
    if ids is not None:
        wanted = {part.strip() for part in ids.split(",")}
    else:
        try:
            lines = Path(str(ids_file)).read_text(encoding="utf-8").splitlines()
        except (OSError, ValueError) as exc:
            raise SystemExit(f"cannot read ids file {ids_file}: {type(exc).__name__}") from None
        wanted = {line.split("#", 1)[0].strip() for line in lines}
    wanted.discard("")
    if not wanted:
        raise SystemExit("the list of ids is empty; nothing was changed")
    return wanted


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", required=True, help="Path to the Remembra SQLite database")
    parser.add_argument(
        "--apply", action="store_true", help="Write the changes (default: dry run); a repair also needs --ids or --ids-file"
    )
    only = parser.add_mutually_exclusive_group()
    only.add_argument("--ids", help="Only these entity ids, separated by commas")
    only.add_argument("--ids-file", help="Only the entity ids in this file, one per line (# starts a comment)")
    parser.add_argument("--backup-file", help="Where --apply saves the old values (default: next to the database)")
    parser.add_argument("--restore", metavar="BACKUP", help="Put back the old values saved by an earlier --apply")
    parser.add_argument("--show-values", action="store_true", help="PRIVATE: also print names, aliases and attributes")
    args = parser.parse_args(argv)

    wanted = read_ids(args.ids, args.ids_file)
    if args.apply and not args.restore and wanted is None:
        parser.error("--apply needs --ids or --ids-file with the reviewed entity ids; nothing was changed")
    conn = connect(args.db, write=args.apply)
    try:
        out: dict[str, Any] = {"entities": conn.execute("SELECT COUNT(*) FROM entities").fetchone()[0]}
        if args.restore:
            changes, review = read_backup(args.restore), []
        else:
            changes, review = plan(conn)
        if wanted is not None:
            out["ids_not_found"] = sorted(wanted - {change.entity_id for change in changes})
            changes = [change for change in changes if change.entity_id in wanted]
        ids = [change.entity_id for change in changes]
        out |= {"to_restore" if args.restore else "to_repair": len(ids), "ids": ids}
        if not args.restore:
            out |= {"needs_review": len(review), "needs_review_ids": review}
        if args.show_values:
            names = dict(conn.execute("SELECT id, canonical_name FROM entities").fetchall())
            out["values"] = [{"name": names.get(change.entity_id), **change._asdict()} for change in changes]

        out["applied"] = args.apply
        if args.apply:
            if changes and not args.restore:
                stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
                target = Path(args.backup_file or f"{args.db}.alias-repair-{stamp}.json")
                try:
                    write_backup(target, changes)
                except OSError as exc:
                    raise SystemExit(f"cannot write backup {target}: {exc.strerror}; nothing was changed") from None
                out["backup"] = str(target)
            try:
                skipped = write_changes(conn, changes) if changes else []
            except sqlite3.OperationalError as exc:
                raise SystemExit(f"database error: {exc}; nothing was changed") from None
            out |= {"written": len(changes) - len(skipped), "skipped_changed": skipped}
        print(json.dumps(out, indent=2))
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
