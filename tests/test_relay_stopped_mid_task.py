"""A session cut off in the middle of its work must not hand off as finished.

Seen in use on 2026-12-24: the user asked for a page, a commit, then a print button. The agent was closed one
second after a quiet first commit in a new repository. The handoff said "nothing committed" and "nothing open",
and the next agent did not know about the button.
"""

from __future__ import annotations

import io
import json
import subprocess
import time
from pathlib import Path

import pytest

from remembra.relay import cli
from remembra.relay.facts import (
    STOPPED_MID_TASK,
    Deadline,
    TranscriptFacts,
    git_facts,
    merge_facts,
    note_stopped_mid_task,
    parse_claude_transcript,
    parse_codex_rollout,
)
from remembra.relay.handoff import build_sections, render_brief
from tests.relay_fixtures import commit, git

ASK = "Build a page. Commit that first. After that comes a SECRETWORD button."


def user(content) -> dict:
    return {"type": "user", "timestamp": "2026-12-24T13:50:00Z", "message": {"role": "user", "content": content}}


def said(*blocks: dict, stop: str | None) -> dict:
    return {"type": "assistant", "message": {"role": "assistant", "content": list(blocks), "stop_reason": stop}}


def text(value: str) -> dict:
    return {"type": "text", "text": value}


def call(key: str, name: str, **tool_input) -> dict:
    return said({"type": "tool_use", "id": key, "name": name, "input": tool_input}, stop="tool_use")


def result(key: str, value: str = "ok") -> dict:
    return user([{"type": "tool_result", "tool_use_id": key, "content": value}])


INTERRUPT = user([text("[Request interrupted by user]")])
EXIT = user("<command-name>/exit</command-name>")
WORK = [user(ASK), call("w", "Write", file_path="index.html"), result("w")]
DONE = said(text("All finished."), stop="end_turn")
OWN_HANDOFF = [call("h", "mcp__remembra__close_session", done=["x"]), result("h")]


def parse(tmp_path: Path, records: list[dict]) -> TranscriptFacts:
    path = tmp_path / "t.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in records))
    return parse_claude_transcript(path)


@pytest.mark.parametrize(
    ("records", "stopped"),
    [
        ([*WORK, INTERRUPT], True),
        ([*WORK, INTERRUPT, EXIT], True),
        ([*WORK, user([text("[Request interrupted by user for tool use]")])], True),
        (WORK, True),  # the window was closed: the record just stops
        (WORK[:2], True),
        ([*WORK, DONE], False),
        ([*WORK, DONE, EXIT], False),
        ([*WORK, INTERRUPT, user("go on"), DONE], False),
        ([*WORK, DONE, user("one more"), call("b", "Bash", command="ls"), INTERRUPT], True),
        ([*WORK, DONE, {**INTERRUPT, "isSidechain": True}], False),
        ([], False),
    ],
)
def test_claude_turn_left_open(tmp_path, records, stopped):
    assert parse(tmp_path, records).stopped_mid_task is stopped


@pytest.mark.parametrize(
    ("events", "stopped"),
    [
        (["task_started", "task_complete"], False),
        (["task_started", "turn_aborted"], True),
        (["task_started", "turn_aborted", "task_started", "task_complete"], False),
        (["task_started"], False),  # Codex can close from a hook before it writes task_complete
    ],
)
def test_codex_turn_aborted(tmp_path, events, stopped):
    path = tmp_path / "r.jsonl"
    path.write_text("".join(json.dumps({"type": "event_msg", "payload": {"type": e}}) + "\n" for e in events))
    assert parse_codex_rollout(path).stopped_mid_task is stopped


def noted(transcript: TranscriptFacts) -> dict:
    facts = merge_facts({"branch": "main"}, transcript, None)
    note_stopped_mid_task(facts, transcript)
    return facts


def test_the_handoff_says_the_rest_is_unknown_and_never_quotes_the_request(tmp_path):
    facts = noted(parse(tmp_path, [*WORK, INTERRUPT]))
    sections = build_sections(facts)
    assert sections["not_done"] == [f"TODO: {STOPPED_MID_TASK}"]
    assert sections["next"] == STOPPED_MID_TASK
    assert "SECRETWORD" not in json.dumps(facts)


def test_known_open_items_come_first(tmp_path):
    todos = call("t", "TodoWrite", todos=[{"content": "print button", "status": "pending"}])
    sections = build_sections(noted(parse(tmp_path, [user(ASK), todos, result("t"), *WORK[1:], INTERRUPT])))
    assert sections["not_done"] == ["TODO: print button", f"TODO: {STOPPED_MID_TASK}"]
    assert sections["next"] == "print button"


@pytest.mark.parametrize(
    "records",
    [
        [*WORK, DONE],  # finished
        [*WORK, *OWN_HANDOFF, INTERRUPT],  # the agent's own handoff covers it
        [user(ASK), INTERRUPT],  # nothing else to record: the close stays empty and is not sent
        [user("<scheduled-task name='x'>go"), *WORK[1:], INTERRUPT],
    ],
)
def test_no_note(tmp_path, records):
    assert STOPPED_MID_TASK not in (noted(parse(tmp_path, records)).get("todos_open") or [])


def test_work_after_the_agents_handoff_is_noted(tmp_path):
    records = [*WORK, *OWN_HANDOFF, user("now more"), call("e", "Edit", file_path="b.html"), result("e"), INTERRUPT]
    assert STOPPED_MID_TASK in noted(parse(tmp_path, records))["todos_open"]


def new_repo(path: Path) -> Path:
    path.mkdir()
    git(path, "init", "-q", "-b", "main")
    return path


def test_first_commit_of_an_empty_repository_is_counted(tmp_path):
    repo = new_repo(tmp_path / "r")
    started = time.time()
    first, second = commit(repo, "a.html", "a\n", "Add page"), commit(repo, "b.html", "b\n", "Add more")
    facts = git_facts(repo, Deadline(10), session_commits=[], started_at=started, started_empty=True)
    assert [c["sha"] for c in facts["commits"]] == [first, second] and facts["commit_range"] == "session-reflog"
    # Unless the start is known to have been empty, nothing changes.
    unknown = git_facts(repo, Deadline(10), session_commits=[], started_at=started)
    assert unknown["commits"] == [] and unknown["commit_range"] == "transcript-no-commits"


def test_a_repository_older_than_the_session_is_not_credited(tmp_path):
    """Started outside any repository, closed inside an existing one: its commits may be someone else's."""
    repo = new_repo(tmp_path / "r")
    commit(repo, "a.html", "a\n", "old work")
    time.sleep(1.1)
    started = time.time()
    commit(repo, "b.html", "b\n", "another session's commit")
    facts = git_facts(repo, Deadline(10), session_commits=[], started_at=started, started_empty=True)
    assert facts["commits"] == []


def test_a_clone_made_in_the_session_is_not_credited(tmp_path):
    source = new_repo(tmp_path / "source")
    commit(source, "a.html", "a\n", "their work")
    started = time.time()
    subprocess.run(["git", "clone", "-q", str(source), str(tmp_path / "c")], check=True, capture_output=True)
    facts = git_facts(tmp_path / "c", Deadline(10), session_commits=[], started_at=started, started_empty=True)
    assert facts["commits"] == []


def test_the_brief_asks_for_a_list_and_does_not_claim_nothing_is_open():
    lines = render_brief({"project_id": "p", "agent_id": "a", "handoff": None, "recent": []}).splitlines()
    assert lines[-2].startswith("If the user asks for more than one thing") and lines[-1].startswith("Before you finish")


@pytest.mark.parametrize(
    ("extra", "hook", "noted_as_stopped"),
    [
        ([], {"hook_event_name": "SessionEnd", "reason": "prompt_input_exit"}, True),
        ([], {"hook_event_name": "PreCompact", "trigger": "auto"}, False),
        (["--checkpoint", "--foreground"], {"hook_event_name": "Stop"}, False),
    ],
)
def test_only_a_real_end_is_a_stop(tmp_path, monkeypatch, capsys, extra, hook, noted_as_stopped):
    """Saves taken while the session goes on (a turn's checkpoint, before compaction) are always inside a turn."""
    home, repo = tmp_path / "home", new_repo(tmp_path / "r")
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("REMEMBRA_API_KEY", "k")
    monkeypatch.setenv("REMEMBRA_URL", "http://127.0.0.1:9")
    commit(repo, "a.html", "a\n", "Add page")
    (repo / "b.html").write_text("wip\n")
    transcript = tmp_path / "t.jsonl"
    parse(tmp_path, [*WORK, INTERRUPT])
    seen: list[dict] = []
    build = cli.build_close_payload

    def spy(*args, **kwargs):
        seen.append(build(*args, **kwargs))
        return seen[-1]

    monkeypatch.setattr(cli, "build_close_payload", spy)
    payload = {"session_id": "s", "cwd": str(repo), "transcript_path": str(transcript), **hook}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    cli.main(["close", "--hook", "claude-code", "--agent", "claude-code", "--dry-run", *extra])
    capsys.readouterr()
    assert seen and (STOPPED_MID_TASK in (seen[-1]["facts"].get("todos_open") or [])) is noted_as_stopped
