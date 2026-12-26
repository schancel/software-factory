#!/usr/bin/env python3
"""repo_status.py never reports broken or unread state as healthy."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import repo_status as rs


def stamp(hours: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=hours)).strftime("%Y%m%dT%H%M%S+0000")


def job(*builds: dict, **extra: object) -> dict:
    return {"id": "J", "name": "Build", "projectName": "P", "builds": {"build": list(builds)}, **extra}


def finished(status: str, **extra: object) -> dict:
    return {"state": "finished", "status": status, "number": "7", **extra}


def test_jobs() -> None:
    running = {"state": "running", "queuedDate": stamp(3)}
    state = lambda *builds: rs.judge_job(job(*builds))[0]
    assert state(finished("SUCCESS"), finished("FAILURE")) == "green"
    assert state(finished("FAILURE"), finished("SUCCESS")) == "bad"
    assert state(finished("UNKNOWN", canceledInfo={"timestamp": stamp(1)})) == "bad"
    assert state(running, finished("SUCCESS")) == "pending"
    assert state(running, finished("FAILURE")) == "bad", "a rerun does not hide a red build"
    assert state({"state": "queued", "queuedDate": stamp(0.1)}) == "pending"
    assert state({"state": "queued", "queuedDate": stamp(5)}) == "bad"
    assert state({**running, "status": "FAILURE"}, finished("SUCCESS")) == "bad"
    assert state() == "never"
    assert rs.judge_job(job(finished("FAILURE"), paused=True))[0] == "paused"


def test_checks() -> None:
    assert rs.check_state([]) == "without checks"
    assert rs.check_state([{"conclusion": "SUCCESS"}, {"state": "FAILURE"}]) == "failing"
    assert rs.check_state([{"conclusion": "SUCCESS"}, {"conclusion": "", "status": "IN_PROGRESS"}]) == "pending"
    assert rs.check_state([{"conclusion": "SUCCESS"}, {"state": "SUCCESS"}]) == "green"
    assert rs.check_state([{"conclusion": "SKIPPED"}]) == "with only skipped checks"
    assert rs.check_state([{"conclusion": "SKIPPED"}, {"conclusion": "SUCCESS"}]) == "green"


def test_slug() -> None:
    for url in ("git@github.com:a/b.git", "https://github.com/a/b", "ssh://git@github.com:443/a/b.git"):
        assert rs.github_slug(url) == "a/b", url
    assert rs.github_slug("git@example.com:a/b.git") is None


def test_unread_sources_say_so() -> None:
    env = {"TEAMCITY_URL": "https://ci.invalid", "TEAMCITY_TOKEN": "secret"}
    with mock.patch.dict(os.environ, env), mock.patch.object(rs, "run", side_effect=rs.Unavailable("down")) as run:
        assert "not checked" in rs.teamcity_lines("a/b")[0]
        assert "secret" not in " ".join(run.call_args.args), "the token stays out of the arguments"
        assert "not checked" in rs.pull_request_lines("a/b", Path("."))[0]
    with mock.patch.dict(os.environ, {"TEAMCITY_URL": "https://ci.invalid"}, clear=True):
        assert "not checked" in rs.teamcity_lines("a/b")[0]


def test_downstream_failures_are_counted() -> None:
    cause, effect = finished("FAILURE", statusText="Exit code 1"), finished("FAILURE", statusText="Snapshot dependency failed: x")
    env = {"TEAMCITY_URL": "https://ci.invalid", "TEAMCITY_TOKEN": "t"}
    for builds, expected in (((cause, effect), 3), ((effect,), 2)):
        reply = json.dumps({"buildType": [job(build) for build in builds]})
        with mock.patch.dict(os.environ, env), mock.patch.object(rs, "run", return_value=reply):
            lines = rs.teamcity_lines("a/b")
        assert len(lines) == expected and f"{len(builds)} BROKEN" in lines[0], lines
        assert "Build" in lines[-1], "a stopped job keeps its name"


def test_hooks(tmp: Path) -> None:
    with mock.patch.dict(os.environ, {"XDG_CACHE_HOME": str(tmp)}), mock.patch.object(rs, "report", return_value="R"):
        reply = rs.hook_reply("claude", {"cwd": "."})
        assert reply["hookSpecificOutput"] == {"hookEventName": "SessionStart", "additionalContext": "R"}
        assert rs.hook_reply("claude", {"cwd": ".", "hookEventName": "x"}) == {}, "Grok running Claude's hook"
        grok = {"cwd": ".", "sessionId": "s"}
        assert rs.hook_reply("grok", grok)["hookSpecificOutput"]["additionalContext"] == "R"
        assert rs.hook_reply("grok", grok) == {}, "once per session"
        agy = {"workspacePaths": ["."], "conversationId": "c"}
        assert rs.hook_reply("antigravity", agy) == {"injectSteps": [{"ephemeralMessage": "R"}]}
        assert rs.hook_reply("antigravity", agy) == {}


def test_local_repository(tmp: Path) -> None:
    assert rs.report(tmp) == "", "silent outside a repository"
    subprocess.run(["git", "init", "-q", "-b", "main", str(tmp)], check=True)
    (tmp / "new").write_text("x")
    subprocess.run(["git", "-C", str(tmp), "config", "status.showUntrackedFiles", "no"], check=True)
    assert "1 uncommitted paths" in rs.report(tmp)
    with mock.patch.dict(os.environ, {"GIT_TEST_ASSUME_DIFFERENT_OWNER": "1"}):
        assert "not checked" in rs.report(tmp), "an unreadable repository is not an absent one"


def test_workspace(tmp: Path) -> None:
    for name in ("one", "two"):
        assert rs.report(tmp) == "", "fewer than two repositories is not a workspace"
        subprocess.run(["git", "init", "-q", str(tmp / name)], check=True)
    pulls = json.dumps([{"number": 3, "repository": {"nameWithOwner": "a/b"}}])
    real = rs.run
    with mock.patch.dict(os.environ, {"TEAMCITY_URL": ""}), mock.patch.object(
        rs, "run", side_effect=lambda *a, **k: pulls if a[0] == "gh" else real(*a, **k)
    ):
        assert "2 repositories" in rs.report(tmp) and "a/b#3" in rs.report(tmp)
        subprocess.run(["git", "init", "-q", str(tmp)], check=True)
        assert "Workspace status" in rs.report(tmp), "also when the folder is itself a local repository"


def test_ready_to_remove(tmp: Path) -> None:
    merged = json.dumps([{"headRefName": "done", "headRefOid": "abc"}])
    main = {"worktree": "/main"}
    done = {"worktree": str(tmp), "HEAD": "abc", "branch": "refs/heads/done"}

    def line(tree: dict, status: str = "") -> str:
        with mock.patch.object(rs, "run", side_effect=lambda *a, **k: merged if a[0] == "gh" else status):
            return rs.worktree_lines("a/b", tmp, [main, tree], "main")[0]

    assert "ready to remove" in line(done)
    assert "ready to remove" not in line({**done, "branch": "refs/heads/follow-up"})
    assert "ready to remove" not in line({**done, "locked": ""})
    assert "ready to remove" not in line(done, "?? new")


def test_out_of_time_and_bad_input() -> None:
    with mock.patch.object(rs, "DEADLINE", 0):
        assert "not checked" in rs.report(Path("."))
    for payload in ('{"cwd": 5}', '{"cwd": "a\\u0000b"}', "[]", ""):
        result = subprocess.run(
            [sys.executable, rs.__file__, "--hook", "claude"], input=payload, capture_output=True, text=True
        )
        assert result.returncode == 0 and isinstance(json.loads(result.stdout), dict), payload


if __name__ == "__main__":
    test_jobs()
    test_checks()
    test_slug()
    test_unread_sources_say_so()
    test_out_of_time_and_bad_input()
    test_downstream_failures_are_counted()
    for test in (test_hooks, test_local_repository, test_workspace, test_ready_to_remove):
        with tempfile.TemporaryDirectory() as directory:
            test(Path(directory))
    print("ok")
