"""scripts/maintenance/repair_entity_aliases.py, run for real on temporary databases with the production schema."""

from __future__ import annotations

import importlib.util
import json
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from remembra.config import Settings
from remembra.core.time import utcnow
from remembra.services.sleep_time import SleepTimeWorker
from remembra.storage.database import Database

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "maintenance" / "repair_entity_aliases.py"
SPEC = importlib.util.spec_from_file_location("repair_entity_aliases_under_test", SCRIPT)
assert SPEC and SPEC.loader
repair = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = repair
SPEC.loader.exec_module(repair)

GLUED = '["Sammy"],["Ms. Reed", "sammy"],[]'
ROWS: dict[str, Any] = {
    "glued": GLUED,
    "glued-after-empty": '["Bo"],,["Bobby"]',
    "json-null": "null",
    "json-string": '"Solo"',
    "plain-text": "Ann, Annie",
    # needs a person
    "cut-off": '["Kim"],["Kimb',
    "mixed": '["Kim"],Kimmy',
    "number": "42",
    "object": '{"a": "Kim"}',
    # untouched
    "blank": "  ",
    "empty": "",
    "null": None,
    "odd-list": '["Zed", 1,  ["x"]]',
    "valid": '["Sama",  "Zoë"]',
}
REPAIRED = {
    "glued": ["Sammy", "Ms. Reed"],
    "glued-after-empty": ["Bo", "Bobby"],
    "json-null": [],
    "json-string": ["Solo"],
    "plain-text": ["Ann", "Annie"],
}
REVIEW = ["cut-off", "mixed", "number", "object"]
ALL = ("--ids", ",".join(REPAIRED), "--apply")


@pytest.fixture()
async def db_path(tmp_path: Path) -> str:
    # A folder name that breaks a carelessly built sqlite URI.
    folder = tmp_path / "data dir?#%20"
    folder.mkdir()
    path = str(folder / "remembra.db")
    db = Database(path)
    await db.connect()
    await db.init_schema()
    await db.close()
    conn = sqlite3.connect(path)
    with conn:
        conn.executemany(
            "INSERT INTO entities (id, user_id, canonical_name, aliases, type, created_at, updated_at)"
            " VALUES (?, 'u', 'Secret ' || ?, ?, 'person', 't0', 't0')",
            [(key, key, value) for key, value in ROWS.items()],
        )
    conn.close()
    return path


def _aliases(path: str) -> dict[str, Any]:
    conn = sqlite3.connect(path)
    try:
        return dict(conn.execute("SELECT id, aliases FROM entities").fetchall())
    finally:
        conn.close()


def _set(path: str, entity_id: str, value: str) -> None:
    conn = sqlite3.connect(path)
    with conn:
        conn.execute("UPDATE entities SET aliases = ? WHERE id = ?", (value, entity_id))
    conn.close()


def _run(path: str, *args: str) -> dict[str, Any]:
    """Run the script as an operator would, in its own process."""
    done = subprocess.run([sys.executable, str(SCRIPT), "--db", path, *args], capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def test_dry_run_changes_nothing_and_prints_no_names(db_path: str, capsys: pytest.CaptureFixture[str]) -> None:
    before = Path(db_path).read_bytes()
    out = _run(db_path)
    assert (out["entities"], out["applied"]) == (len(ROWS), False)
    assert (out["to_repair"], out["ids"]) == (len(REPAIRED), sorted(REPAIRED))
    assert (out["needs_review"], out["needs_review_ids"]) == (len(REVIEW), REVIEW)
    assert Path(db_path).read_bytes() == before
    assert not list(Path(db_path).parent.glob("*alias-repair*"))

    assert repair.main(["--db", db_path]) == 0
    text = capsys.readouterr().out
    assert not [word for word in ("Secret", "Sammy", "Reed", "Bobby", "Solo", "Annie", "Kim", "Sama") if word in text]
    assert repair.main(["--db", db_path, "--show-values"]) == 0
    text = capsys.readouterr().out
    assert "Secret glued" in text and "Ms. Reed" in text


def test_apply_backup_restore_and_second_runs(db_path: str) -> None:
    out = _run(db_path, *ALL)
    assert (out["written"], out["skipped_changed"]) == (len(REPAIRED), [])
    after = _aliases(db_path)
    assert {key: json.loads(after[key]) for key in REPAIRED} == REPAIRED
    assert {k: v for k, v in after.items() if k not in REPAIRED} == {k: v for k, v in ROWS.items() if k not in REPAIRED}

    backup = Path(out["backup"])
    assert stat.S_IMODE(backup.stat().st_mode) == 0o600
    assert {row["entity_id"]: row["old_aliases"] for row in json.loads(backup.read_text())} == {k: ROWS[k] for k in REPAIRED}

    again = _run(db_path, *ALL)
    assert (again["to_repair"], again["written"], "backup" in again) == (0, 0, False)
    assert _aliases(db_path) == after

    # Undo: dry run first, and a row edited since the repair keeps its new value.
    _set(db_path, "plain-text", '["Edited"]')
    assert _run(db_path, "--restore", str(backup))["to_restore"] == len(REPAIRED)
    assert _aliases(db_path)["glued"] == after["glued"]
    undo = _run(db_path, "--restore", str(backup), "--apply")
    assert (undo["written"], undo["skipped_changed"]) == (len(REPAIRED) - 1, ["plain-text"])
    assert _aliases(db_path) == ROWS | {"plain-text": '["Edited"]'}
    assert _run(db_path, "--restore", str(backup), "--apply")["written"] == 0


def test_only_reviewed_ids_are_written(db_path: str, tmp_path: Path) -> None:
    ids_file = tmp_path / "ok.txt"
    ids_file.write_text("# reviewed\nglued  # fine\n\nvalid\ncut-off\n")
    out = _run(db_path, "--ids-file", str(ids_file), "--apply")
    assert (out["ids"], out["written"], out["ids_not_found"]) == (["glued"], 1, ["cut-off", "valid"])
    assert _aliases(db_path) == ROWS | {"glued": json.dumps(REPAIRED["glued"])}
    out = _run(db_path, "--ids", "json-null, plain-text", "--apply")
    assert out["ids"] == ["json-null", "plain-text"]


@pytest.mark.parametrize("args", [[], ["--ids", " , "], ["--ids-file", "EMPTY"], ["--ids-file", "MISSING"]])
def test_an_empty_or_missing_id_list_never_means_every_row(db_path: str, tmp_path: Path, args: list[str]) -> None:
    (tmp_path / "EMPTY").write_text("# nothing approved\n")
    args = [str(tmp_path / arg) if arg.isupper() else arg for arg in args]
    with pytest.raises(SystemExit):
        repair.main(["--db", db_path, "--apply", *args])
    assert _aliases(db_path) == ROWS


def test_a_change_between_read_and_write_is_kept_and_reported(
    db_path: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    real_backup = repair.write_backup

    def backup_then_live_write(path: Path, changes: list[Any]) -> None:
        real_backup(path, changes)
        _set(db_path, "glued", '["Live"]')  # another connection commits after the read

    monkeypatch.setattr(repair, "write_backup", backup_then_live_write)
    assert repair.main(["--db", db_path, *ALL]) == 0
    out = json.loads(capsys.readouterr().out)
    assert (out["written"], out["skipped_changed"]) == (len(REPAIRED) - 1, ["glued"])
    assert _aliases(db_path)["glued"] == '["Live"]'


def test_waits_for_a_live_writer_then_keeps_its_change(db_path: str) -> None:
    """The API holds the write lock while the script reads; the script waits and skips the row it changed."""
    api = sqlite3.connect(db_path, isolation_level=None, check_same_thread=False)
    assert api.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    api.execute("BEGIN IMMEDIATE")
    api.execute("UPDATE entities SET aliases = '[\"Live\"]' WHERE id = 'glued'")

    def commit_once_the_script_has_read() -> None:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline and not list(Path(db_path).parent.glob("*alias-repair*")):
            time.sleep(0.02)
        time.sleep(0.5)
        api.execute("COMMIT")

    thread = threading.Thread(target=commit_once_the_script_has_read)
    thread.start()
    try:
        out = _run(db_path, *ALL)
    finally:
        thread.join()
        api.close()
    assert (out["written"], out["skipped_changed"]) == (len(REPAIRED) - 1, ["glued"])
    assert _aliases(db_path)["glued"] == '["Live"]'


def test_a_locked_database_or_unwritable_backup_changes_nothing(
    db_path: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    taken = tmp_path / "taken.json"
    taken.write_text("keep me")
    with pytest.raises(SystemExit, match="nothing was changed"):
        repair.main(["--db", db_path, *ALL, "--backup-file", str(taken)])
    assert taken.read_text() == "keep me"

    monkeypatch.setattr(repair, "BUSY_TIMEOUT_SECONDS", 0.1)
    api = sqlite3.connect(db_path, isolation_level=None)
    api.execute("BEGIN IMMEDIATE")
    with pytest.raises(SystemExit, match="locked; nothing was changed"):
        repair.main(["--db", db_path, *ALL])
    api.execute("ROLLBACK")
    api.close()
    assert _aliases(db_path) == ROWS


def test_a_missing_database_is_not_created(tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match="not found"):
        repair.main(["--db", str(tmp_path / "typo.db"), *ALL])
    assert not (tmp_path / "typo.db").exists()


def _attributes(path: str, entity_id: str) -> Any:
    conn = sqlite3.connect(path)
    try:
        return conn.execute("SELECT attributes FROM entities WHERE id = ?", (entity_id,)).fetchone()[0]
    finally:
        conn.close()


def _set_attributes(path: str, entity_id: str, value: str | None) -> None:
    conn = sqlite3.connect(path)
    with conn:
        conn.execute("UPDATE entities SET attributes = ? WHERE id = ?", (value, entity_id))
    conn.close()


def test_repair_marks_the_row_keeps_other_attributes_and_restore_undoes_both(db_path: str) -> None:
    original = '{"role":  "CEO", "n": {"a": [1]}}'
    _set_attributes(db_path, "glued", original)
    _set_attributes(db_path, "json-string", "")
    _set_attributes(db_path, "json-null", "not an object")  # would be lost: a person has to look
    out = _run(db_path, *ALL)
    assert (out["written"], out["ids_not_found"]) == (len(REPAIRED) - 1, ["json-null"])
    assert "json-null" in out["needs_review_ids"]
    assert _attributes(db_path, "json-null") == "not an object" and _aliases(db_path)["json-null"] == "null"
    assert json.loads(_attributes(db_path, "glued")) == {"role": "CEO", "n": {"a": [1]}, "aliases_unverified": True}
    assert json.loads(_attributes(db_path, "plain-text")) == {"aliases_unverified": True}  # was NULL
    assert _attributes(db_path, "valid") is None

    # Attributes edited since the repair: the whole row is left alone.
    _set_attributes(db_path, "glued-after-empty", '{"edited": 1}')
    undo = _run(db_path, "--restore", out["backup"], "--apply")
    assert undo["skipped_changed"] == ["glued-after-empty"]
    assert (_aliases(db_path)["glued"], _attributes(db_path, "glued")) == (GLUED, original)
    assert _attributes(db_path, "json-string") == "" and _attributes(db_path, "plain-text") is None
    assert _attributes(db_path, "glued-after-empty") == '{"edited": 1}'


def test_a_live_change_to_attributes_only_is_kept(
    db_path: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    real_backup = repair.write_backup

    def backup_then_live_write(path: Path, changes: list[Any]) -> None:
        real_backup(path, changes)
        _set_attributes(db_path, "glued", '{"live": 1}')

    monkeypatch.setattr(repair, "write_backup", backup_then_live_write)
    assert repair.main(["--db", db_path, *ALL]) == 0
    assert json.loads(capsys.readouterr().out)["skipped_changed"] == ["glued"]
    assert (_aliases(db_path)["glued"], _attributes(db_path, "glued")) == (GLUED, '{"live": 1}')


async def _sleep_time_pass(path: str) -> int:
    db = Database(path)
    await db.connect()
    try:
        service = SimpleNamespace(db=db, qdrant=None, embeddings=None, consolidator=None, entity_matcher=None)
        worker = SleepTimeWorker(settings=Settings(openai_api_key="t"), memory_service=service)
        report = await worker.run_consolidation("u")
    finally:
        await db.close()
    assert report.errors == [] and report.memories_scanned > 0  # the entity pass really ran
    return report.entities_resolved


@pytest.mark.parametrize("mark_removed", [False, True])
async def test_the_sleep_time_pass_never_merges_on_repaired_aliases(db_path: str, mark_removed: bool) -> None:
    """ "Sammy" is an alias of the repaired row and the name of another entity."""
    conn = sqlite3.connect(db_path)
    with conn:
        conn.execute(
            "INSERT INTO entities (id, user_id, canonical_name, aliases, type, created_at, updated_at)"
            " VALUES ('sammy', 'u', 'Sammy', '[]', 'person', 't0', 't0')"
        )
        conn.execute(
            "INSERT INTO memories (id, user_id, content, created_at, updated_at) VALUES ('m', 'u', 'note', :now, :now)",
            {"now": utcnow().isoformat()},  # the pass only looks at accounts with recent notes
        )
    conn.close()
    assert _run(db_path, "--ids", "glued", "--apply")["written"] == 1
    if mark_removed:  # control: without the mark this same row does cause a merge
        _set_attributes(db_path, "glued", None)
    assert await _sleep_time_pass(db_path) == (1 if mark_removed else 0)
    assert len({"glued", "sammy"} & set(_aliases(db_path))) == (1 if mark_removed else 2)
