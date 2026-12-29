#!/usr/bin/env python3
"""landing_guard.py refuses landing and commit-message rule breaks and leaves ordinary work alone."""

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
    assert guard.refuse_edit(tmp / "a.txt") is None, "no remote, so no pull request to go through"
    git(tmp, "remote", "add", "origin", "https://example.com/a/b.git")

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
    for name, field in (("write_to_file", "TargetFile"), ("edit_file", "Path")):
        antigravity = {"toolCall": {"name": name, "args": {field: str(tmp / "a.txt")}}}
        assert guard.judge({**antigravity, "workspacePaths": [str(tmp)]}), name


def test_submodule(tmp: Path) -> None:
    for name in ("library", "app"):
        (tmp / name).mkdir()
        git(tmp / name, "init", "-b", "main")
        git(tmp / name, "commit", "--allow-empty", "-m", "init")
    git(tmp / "app", "-c", "protocol.file.allow=always", "submodule", "add", str(tmp / "library"), "sub")
    git(tmp / "app", "commit", "-m", "sub")
    git(tmp / "app", "worktree", "add", "-b", "w", ".worktrees/w")
    git(tmp / "app", "remote", "add", "origin", "https://example.com/a/b.git")
    git(tmp / "app/.worktrees/w", "-c", "protocol.file.allow=always", "submodule", "update", "--init")
    assert guard.refuse_edit(tmp / "app/sub/a")
    assert guard.refuse_edit(tmp / "app/.worktrees/w/sub/a") is None
    git(tmp, "init", "-b", "main")
    git(tmp, "add", "app")
    assert guard.refuse_edit(tmp / "app/a"), "being recorded in a local-only repository removes no protection"


def test_edit_outside_a_repository(tmp: Path) -> None:
    assert guard.refuse_edit(tmp / "a.txt") is None


def test_temporary() -> None:
    home = Path("/srv/repos/app")
    for command in (
        "git worktree add /tmp/x",
        "git worktree add -b topic /tmp/x main",
        "git -C /srv/repos/app worktree add /tmp/x",
        "cd /tmp && git clone https://example.com/a/b.git",
        "D=/tmp/x; git clone https://example.com/a/b $D",
        "git clone --depth 1 https://example.com/a/b /tmp/b",
        "gh repo clone a/b /tmp/b",
        "cd /tmp\ngit clone u/b",
        "git clone u/b /tmp/x # isn't kept",
        "git clone u/b $(mktemp -d)",
        "D=$(mktemp -d); git clone u/b $D",
        "export D=/tmp/x; git clone u/b \"$D\"",
        "pushd /tmp && git clone u/b",
        "for r in a b; do git clone u/$r /tmp/$r; done",
        "git clone u/b /tmp/b > log 2>&1",
        "cat <<'EOF' > n\nx\nEOF\ngit clone a /tmp/a",
        "((n = 1 << 4))\ngit clone a /tmp/a",
        "git commit -m \"$(cat <<'EOF'\nx\nEOF)\" && git clone a /tmp/a",
        "git --git-dir /r/.git worktree add /tmp/x",
    ):
        assert guard.Shell(home).run(command), command
    for command in (
        "git worktree add -b topic .worktrees/topic origin/main",
        "git clone https://example.com/a/b",
        "ls /tmp",
        "echo 'git clone x /tmp/x'",
        "git commit -m 'title' -m 'no git worktree add /tmp/x'",
        "git worktree list",
        "cat > notes <<'EOF'\ngit clone a /tmp/a\nEOF\n",
        "cat <<'END-X' > n; cat <<-B\ngit clone a /tmp/a\nEND-X\ngit clone a /tmp/a\n\tB\n",
        "(cd /tmp && ls); git clone u/b",
        "cd /tmp; cd -; git clone u/b",
        "cd /tmp | cat; git clone u/b",
        "cd /tmp && git clone u/b \"$SOMEWHERE_UNSET/b\"",
        "git clone u/b > /tmp/log 2>&1",
        "git commit -m \"$(cat <<'EOF'\ngit clone a /tmp/a\nEOF)\"",
        "cat <<'EOF' > n\r\ngit clone a /tmp/a\r\nEOF\r\n",
        "cat <<'EOF' > n\ngit clone a /tmp/a\n",
        "cd /tmp; cd; git clone u/b",
        "ls # then git clone u/b /tmp/x",
        "cd \"$SOMEWHERE_UNSET\" && git clone u/b",
        "git clone u/b '$(mktemp -d)'",
    ):
        assert guard.Shell(home).run(command) is None, command


def merge(command: str, checks: list[dict] | None) -> tuple[str, list[str]]:
    view = mock.Mock(returncode=0 if checks is not None else 1, stdout=json.dumps({
        "url": "https://git.example/a/b/pull/5", "statusCheckRollup": checks, "baseRefName": "main", "headRefOid": "abc"}))
    with mock.patch.object(guard.subprocess, "run", return_value=view) as run, \
            mock.patch.object(guard, "refuse_behind", return_value=None):
        reason = guard.Shell(Path("/srv")).run(command)
    return reason or "", run.call_args.args[0] if run.called else []


def test_behind() -> None:
    view = mock.Mock(returncode=0, stdout=json.dumps({
        "url": "https://git.example/a/b/pull/5", "statusCheckRollup": [{"name": "t", "conclusion": "SUCCESS"}],
        "baseRefName": "release/1", "headRefOid": "abc"}))

    def compare(result: object) -> tuple[str, list[str]]:
        with mock.patch.object(guard.subprocess, "run", side_effect=[view, result]) as run:
            reason = guard.Shell(Path("/srv")).run("gh pr merge 5 -R a/b --squash --body 'why'")
        return reason or "", run.call_args.args[0]

    reason, called = compare(mock.Mock(returncode=0, stdout="0\n"))
    assert reason == ""
    assert called == ["gh", "api", "--hostname", "git.example", "repos/a/b/compare/release%2F1...abc", "--jq", ".behind_by"]
    reason = compare(mock.Mock(returncode=0, stdout="2\n"))[0]
    assert "2 commit(s) behind release/1" in reason and "gh pr update-branch https://git.example/a/b/pull/5" in reason
    for unread in (mock.Mock(returncode=1, stdout='{"message": "Not Found"}'), mock.Mock(returncode=0, stdout="null\n"),
                   guard.subprocess.TimeoutExpired("gh", 8), OSError()):
        assert "could not read" in compare(unread)[0], unread


def test_merges() -> None:
    passed, failed = {"name": "t", "conclusion": "SUCCESS"}, {"context": "c", "state": "FAILURE"}
    running = {"name": "r", "conclusion": "", "status": "IN_PROGRESS"}
    command = "cd /srv/x && gh pr merge 5 -R a/b --squash --body 'why 7'"
    assert merge(command, [passed]) == ("", ["gh", "pr", "view", "5", "-R", "a/b", "--json",
                                             "url,statusCheckRollup,baseRefName,headRefOid"])
    assert "c: failure" in merge(command, [passed, failed])[0]
    assert "r: in_progress" in merge(command, [passed, running])[0]
    skipped = {"name": "s", "conclusion": "SKIPPED"}
    assert merge(command, [passed, skipped])[0] == "", "a check that does not apply to the change"
    assert merge(command, [passed, {"name": "n", "conclusion": "NEUTRAL"}])[0] == ""
    assert "every check was skipped" in merge(command, [skipped])[0]
    assert "c: failure" in merge(command, [passed, skipped, failed])[0]
    assert "fixing that is now part of this task" in merge(command, [])[0]
    assert "could not be read" in merge(command, None)[0]
    assert merge("gh pr merge --squash", [failed])[0], "the current branch's pull request"
    assert merge("gh api -X PUT repos/a/b/pulls/5/merge", [failed])[0]
    for command, target in (
        ("GH_REPO=a/b gh pr merge 5", ["5", "-R", "a/b"]),
        ("export GH_REPO=a/b; gh pr merge 5", ["5", "-R", "a/b"]),
        ("gh pr merge 5 -Ra/b", ["5", "-R", "a/b"]),
        ("gh -R a/b pr merge 5", ["5", "-R", "a/b"]),
        ("gh pr merge -st 'a title' 5", ["5"]),
        ("gh pr merge 5 --squash 2>&1 | tail -3", ["5"]),
        ("gh pr merge --squash > /tmp/log 2>&1", []),
        ("gh pr merge &>/dev/null --squash", []),
        ("x=$(case a in a) echo b;; esac); gh pr merge 5", ["5"]),
        ("gh pr merge 5 --squash # don't wait", ["5"]),
        ("while ! timeout 60 gh pr merge 5; do sleep 1; done", ["5"]),
        ('echo "$(gh pr merge 5)"', ["5"]),
        ("gh api --method=PUT repos/{owner}/{repo}/pulls/5/merge", ["5"]),
    ):
        reason, called = merge(command, [failed])
        assert reason and called[3:-2] == target, (command, called)
    for command in ("PR=$(cat n); gh pr merge $PR", "for p in 1 2; do gh pr merge $p; done", "cd $(cat d) && gh pr merge 5"):
        assert "written out" in merge(command, [passed])[0], command
    assert merge("cd $(cat d) && gh pr merge 5 -R a/b", [passed])[0] == ""
    for line in ("It's done", "1) one", 'an odd " mark', "a `tick", "(open", "case x in", "# note"):
        body = f"\"$(cat <<'EOF'\n{line}\ngh pr merge 7\nEOF\n)\""
        assert merge(f"gh pr merge 5 --body {body} -R a/b", [failed])[1][3:-2] == ["5", "-R", "a/b"], line
        assert merge(f"git commit -m {body} && gh pr merge 5", [failed])[1][3:-2] == ["5"], line
        assert merge(f"gh pr create --body {body}", [failed]) == ("", []), line
    for command in (
        "gh pr merge -h", "command -v gh pr merge", "ls # x; gh pr merge 5", "gh api repos/a/b/pulls/5/merge",
        "gh api -X POST repos/a/b/issues/3/comments -f body='repos/a/b/pulls/9/merge'",
    ):
        assert merge(command, [failed]) == ("", []), command
    assert merge("gh pr view 5", [failed]) == ("", [])
    assert merge("gh pr create --body 'then gh pr merge 5'", [failed]) == ("", [])


def test_squash_body() -> None:
    passed = {"name": "t", "conclusion": "SUCCESS"}
    for command in (
        "gh pr merge 5 --squash",
        "gh pr merge 5 -s",
        "gh pr merge 5 --squash --body ''",
        "gh pr merge 5 --squash --body '   '",
        "gh pr merge 5 --squash -b ''",
        "gh pr merge 5 --squash --body-file ''",
    ):
        reason, _ = merge(command, [passed])
        assert "requires a non-empty commit body" in reason, (command, reason)
    for command in (
        "gh pr merge 5 --squash --body 'Rationale and verification.'",
        "gh pr merge 5 -s -b 'Rationale and verification.'",
        "gh pr merge 5 --squash -F body.md",
        "gh pr merge 5 --squash --body-file body.md",
        "gh pr merge 5 --merge",
        "gh pr merge 5 --rebase",
        "gh pr merge 5",
    ):
        assert merge(command, [passed])[0] == "", command


def test_commit_body() -> None:
    home = Path("/srv/repos/app")
    for command in (
        'git commit -m "short subject"',
        'git commit -m "short subject\n\n"',
        'git commit -m "short subject" -m "   "',
        'git commit -am "short subject"',
        'git commit --amend -m "short subject"',
        'git -C /srv/repos/app commit -m "short subject"',
    ):
        reason = guard.Shell(home).run(command)
        assert reason and "no body after the subject line" in reason, (command, reason)
    for command in (
        'git commit -m "short subject" -m "Why this changed and how it was verified."',
        'git commit -m "short subject\n\nWhy this changed."',
        'git commit --message="short subject" --message="Why this changed."',
        'git commit -am "short subject" -m "Why this changed."',
        "git commit --amend --no-edit",
        "git commit -F msg.txt",
        "git commit --file msg.txt",
        "git commit --fixup HEAD",
        "git commit --squash HEAD",
        "git commit -C HEAD",
        "git commit -c HEAD",
        "git commit",
        "git commit -m \"$(cat <<'EOF'\nshort subject\n\nWhy this changed.\nEOF\n)\"",
    ):
        assert guard.Shell(home).run(command) is None, command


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
    test_squash_body()
    test_commit_body()
    test_behind()
    test_replies()
    for test in (test_edits, test_submodule, test_edit_outside_a_repository):
        with tempfile.TemporaryDirectory() as directory:
            test(Path(directory).resolve())
    print("ok")
