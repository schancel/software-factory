#!/usr/bin/env python3
"""landing_guard.py refuses the three rule breaks and leaves ordinary work alone."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

import landing_guard as guard


def git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false",
                    *args], cwd=cwd, check=True, capture_output=True)


def test_edits(tmp: Path) -> None:
    git(tmp, "init", "-b", "main")
    (tmp / ".gitignore").write_text(".worktrees/\n.env\n")
    git(tmp, "add", ".")
    git(tmp, "commit", "-m", "init")
    git(tmp, "worktree", "add", "-b", "w", ".worktrees/w")

    def edit(path: str) -> str | None:
        return guard.judge({"tool_name": "Edit", "tool_input": {"file_path": path}, "cwd": str(tmp)})

    assert "worktree add" in (edit(str(tmp / "a.txt")) or "")
    assert edit("new/folder/a.txt"), "relative paths and new folders"
    assert edit(str(tmp / ".worktrees/w/a.txt")) is None
    assert edit(str(tmp / ".env")) is None, "ignored files do not dirty the checkout"
    patch = "*** Begin Patch\n*** Update File: a.txt\n@@\n-x\n+y\n*** End Patch"
    codex = {"tool_name": "apply_patch", "tool_input": {"command": patch}}
    assert guard.judge({**codex, "cwd": str(tmp)})
    assert guard.judge({**codex, "cwd": str(tmp / ".worktrees/w")}) is None
    antigravity = {"toolCall": {"name": "write_to_file", "args": {"TargetFile": str(tmp / "a.txt")}}}
    assert guard.judge({**antigravity, "workspacePaths": [str(tmp)]})


def test_edit_outside_a_repository(tmp: Path) -> None:
    assert guard.refuse_edit(tmp / "a.txt") is None


def test_temporary() -> None:
    home = Path("/srv/repos/app")
    for command in (
        "git worktree add /tmp/x",
        "git worktree add -b topic /private/tmp/x main",
        "git -C /srv/repos/app worktree add /tmp/x",
        "cd /tmp && git clone https://example.com/a/b.git",
        "D=/tmp/x; git clone https://example.com/a/b $D",
        "git clone --depth 1 https://example.com/a/b /tmp/b",
        "gh repo clone a/b /tmp/b",
        "cd /tmp\ngit clone u/b",
    ):
        assert guard.refuse_command(command, home), command
    for command in (
        "git worktree add -b topic .worktrees/topic origin/main",
        "git clone https://example.com/a/b",
        "ls /tmp",
        "echo 'git clone x /tmp/x'",
        "git commit -m 'no git worktree add /tmp/x'",
        "git worktree list",
        "cat > notes <<'EOF'\ngit clone a /tmp/a\nEOF\n",
    ):
        assert guard.refuse_command(command, home) is None, command


def merge(command: str, checks: list[dict] | None) -> tuple[str, list[str]]:
    view = mock.Mock(returncode=0 if checks is not None else 1,
                     stdout=json.dumps({"url": "URL", "statusCheckRollup": checks}))
    with mock.patch.object(guard.subprocess, "run", return_value=view) as run:
        reason = guard.refuse_command(command, Path("/srv"))
    return reason or "", run.call_args.args[0] if run.called else []


def test_merges() -> None:
    passed, failed = {"name": "t", "conclusion": "SUCCESS"}, {"context": "c", "state": "FAILURE"}
    running = {"name": "r", "conclusion": "", "status": "IN_PROGRESS"}
    command = "cd /srv/x && gh pr merge 5 -R a/b --squash --body 'why 7'"
    assert merge(command, [passed]) == ("", ["gh", "pr", "view", "5", "-R", "a/b", "--json", "url,statusCheckRollup"])
    assert "c: failure" in merge(command, [passed, failed])[0]
    assert "r: in_progress" in merge(command, [passed, running])[0]
    assert "s: skipped" in merge(command, [{"name": "s", "conclusion": "SKIPPED"}])[0]
    assert "fixing that is now part of this task" in merge(command, [])[0]
    assert "could not be read" in merge(command, None)[0]
    assert merge("gh pr merge --squash", [failed])[0], "the current branch's pull request"
    assert merge("gh api -X PUT repos/a/b/pulls/5/merge", [failed])[0]
    assert merge("gh pr view 5", [failed]) == ("", [])
    assert merge("gh pr create --body 'then gh pr merge 5'", [failed]) == ("", [])


def test_replies() -> None:
    def reply(harness: str, payload: str) -> str:
        result = subprocess.run([sys.executable, guard.__file__, "--hook", harness], input=payload,
                                capture_output=True, text=True)
        assert result.returncode == 0
        return result.stdout

    bad = json.dumps({"tool_name": "Bash", "tool_input": {"command": "git clone a/b /tmp/b"}, "cwd": "/"})
    assert json.loads(reply("claude", bad))["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert json.loads(reply("antigravity", bad))["decision"] == "deny"
    for payload in ("", "[]", '{"tool_input": 3}', '{"tool_name": "Bash", "tool_input": {"command": "echo \'"}}'):
        assert reply("codex", payload) == "", payload
        assert json.loads(reply("antigravity", payload)) == {}


if __name__ == "__main__":
    test_temporary()
    test_merges()
    test_replies()
    for test in (test_edits, test_edit_outside_a_repository):
        with tempfile.TemporaryDirectory() as directory:
            test(Path(directory).resolve())
    print("ok")
