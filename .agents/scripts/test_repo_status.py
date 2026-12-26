#!/usr/bin/env python3
"""repo_status.py never reports broken or unread state as healthy."""

from __future__ import annotations

import os
import subprocess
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
    assert state() == "never"
    assert rs.judge_job(job(finished("FAILURE"), paused=True))[0] == "paused"


def test_checks() -> None:
    assert rs.check_state([]) == "without checks"
    assert rs.check_state([{"conclusion": "SUCCESS"}, {"state": "FAILURE"}]) == "failing"
    assert rs.check_state([{"conclusion": "SUCCESS"}, {"conclusion": "", "status": "IN_PROGRESS"}]) == "pending"
    assert rs.check_state([{"conclusion": "SUCCESS"}, {"state": "SUCCESS"}]) == "green"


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
    assert "1 uncommitted paths" in rs.report(tmp)


if __name__ == "__main__":
    test_jobs()
    test_checks()
    test_slug()
    test_unread_sources_say_so()
    for test in (test_hooks, test_local_repository):
        with tempfile.TemporaryDirectory() as directory:
            test(Path(directory))
    print("ok")
