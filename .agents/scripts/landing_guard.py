#!/usr/bin/env python3
"""Refuse a tool call that breaks one of three landing rules.

1. No file edits in a repository's main checkout; work in a linked worktree.
2. No worktrees or clones in a temporary directory.
3. No pull request merge until its checks have all finished and passed.

Runs before a tool call as a harness hook: hook JSON on stdin, a refusal on
stdout. It covers edit tools and plainly written commands. A file written by a
shell command, or a merge run inside a script, is not seen.

LANDING_GUARD_CI_HELP is appended to a refused merge: where this machine's
working example of pull request checks lives.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path

EDIT_PATHS = ("file_path", "filePath", "path", "notebook_path", "target_file", "TargetFile")
COMMANDS = ("command", "CommandLine")
CLONE_VALUE_FLAGS = {"-b", "--branch", "-o", "--origin", "--depth", "--reference", "-c", "--config", "-j", "--jobs",
                     "-u", "--upload-pack", "--filter", "--separate-git-dir", "--template", "--shallow-since"}
WORKTREE_VALUE_FLAGS = {"-b", "-B", "--reason"}
MERGE_VALUE_FLAGS = {"-b", "--body", "-F", "--body-file", "-t", "--subject", "-A", "--author-email",
                     "--match-head-commit", "-R", "--repo"}
PATCH_FILE = re.compile(r"^\*\*\* (?:(?:Add|Update|Delete) File|Move to): (.+)$", re.M)
HEREDOC = re.compile(r"<<-?\s*(['\"]?)(\w+)\1([^\n]*)\n.*?^\s*\2\s*$", re.S | re.M)


def git(cwd: Path, *args: str) -> str | None:
    result = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, timeout=10, check=False)
    return result.stdout.strip() if result.returncode == 0 else None


def refuse_edit(path: Path) -> str | None:
    folder = path.parent
    while not folder.is_dir():
        folder = folder.parent
    dirs = git(folder, "rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir", "--show-toplevel")
    if not dirs:
        return None
    git_dir, common_dir, top = dirs.splitlines()
    if git_dir != common_dir or git(folder, "check-ignore", "-q", str(path)) is not None:
        return None
    return (
        f"{path} is in the main checkout of {top}. Make the change in a worktree instead: "
        f"git -C {shlex.quote(top)} worktree add -b <branch> .worktrees/<branch> origin/<default branch>, then edit it there."
    )


def refuse_temporary(kind: str, target: Path) -> str | None:
    roots = {Path(p).resolve() for p in ("/tmp", "/var/tmp", "/var/folders", tempfile.gettempdir())}
    resolved = target.resolve()
    if not any(resolved == root or root in resolved.parents for root in roots):
        return None
    return (
        f"This would put a {kind} in a temporary directory ({target}), where a reboot or cleanup deletes the work. "
        "Put worktrees under <repo>/.worktrees/ and clones beside the other repositories."
    )


def refuse_clone(arguments: list[str], cwd: Path) -> str | None:
    if not arguments:
        return None
    name = re.sub(r"\.git$", "", re.split(r"[/:]", arguments[0].rstrip("/"))[-1])
    return refuse_temporary("clone", cwd / (arguments[1] if len(arguments) > 1 else name))


def refuse_merge(cwd: Path, pull: str | None, repo: str | None) -> str | None:
    command = ["gh", "pr", "view", *([pull] if pull else []), *(["-R", repo] if repo else []),
               "--json", "url,statusCheckRollup"]
    try:
        result = subprocess.run(command, cwd=cwd, capture_output=True, text=True, timeout=20, check=False)
        view = json.loads(result.stdout) if result.returncode == 0 else None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        view = None
    if view is None:
        return "Merge refused: the pull request's checks could not be read. Run `gh pr checks` and resolve the error first."
    checks = view["statusCheckRollup"] or []
    if not checks:
        return (
            f"Merge refused: no check has reported on {view['url']}. If CI has only just started, wait for it. "
            "Otherwise this repository's pull request testing is not set up properly, and fixing that is now part of "
            "this task: make CI build every pull request, run the repository's real tests, and report the result to "
            "GitHub as a check on the pull request's head commit. Then get this pull request green. Do not add a "
            f"check that always passes, and do not merge another way. {os.environ.get('LANDING_GUARD_CI_HELP', '')}"
        ).strip()
    bad = []
    for check in checks:
        state = (check.get("conclusion") or check.get("state") or check.get("status") or "unknown").upper()
        if state != "SUCCESS":
            bad.append(f"{check.get('name') or check.get('context')}: {state.lower()}")
    if not bad:
        return None
    return (
        f"Merge refused: {view['url']} has checks that have not passed ({', '.join(bad[:6])}). Wait for running checks. "
        "For a failed, cancelled or skipped one, read its log and fix the cause in the code, the test or the pipeline. "
        "Do not rerun until it passes, weaken the check, or merge another way."
    )


def positionals(words: list[str], value_flags: set[str]) -> list[str]:
    found, skip = [], False
    for word in words:
        if skip:
            skip = False
        elif word in value_flags:
            skip = True
        elif not word.startswith("-"):
            found.append(word)
    return found


def option(words: list[str], short: str, long: str) -> str | None:
    for index, word in enumerate(words):
        if word in (short, long) and index + 1 < len(words):
            return words[index + 1]
        if word.startswith(long + "="):
            return word[len(long) + 1:]
    return None


def simple_commands(command: str) -> list[list[str]]:
    """The words of each simple command in a shell line; [] if it does not parse."""
    text = HEREDOC.sub(lambda m: m.group(3) + "\n", command).replace("\\\n", " ")
    lexer = shlex.shlex(text, posix=True, punctuation_chars=";&|()\n")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = ""
    commands: list[list[str]] = [[]]
    try:
        for word in lexer:
            if word and not word.strip(";&|()\n"):
                commands.append([])
            else:
                commands[-1].append(word)
    except ValueError:
        return []
    return [words for words in commands if words]


def refuse_command(command: str, cwd: Path) -> str | None:
    variables = dict(os.environ)

    def expand(word: str) -> str:
        word = re.sub(r"\$(?:\{(\w+)\}|(\w+))", lambda m: variables.get(m.group(1) or m.group(2), m.group(0)), word)
        return os.path.expanduser(word)

    for raw in simple_commands(command):
        words = [expand(word) for word in raw]
        while words:
            if match := re.fullmatch(r"(\w+)=(.*)", words[0], re.S):
                variables[match.group(1)] = match.group(2)
            elif words[0] not in {"command", "env", "time", "then", "do", "else", "if", "!", "{"}:
                break
            words.pop(0)
        if not words:
            continue
        name, rest = os.path.basename(words[0]), words[1:]
        reason = None
        if name == "cd" and rest:
            cwd = cwd / rest[-1]
        elif name == "git":
            where = cwd
            while rest and rest[0].startswith("-"):
                if rest[0] == "-C" and len(rest) > 1:
                    where = where / rest[1]
                rest = rest[2:] if rest[0] in {"-C", "-c"} else rest[1:]
            if rest[:2] == ["worktree", "add"]:
                target = positionals(rest[2:], WORKTREE_VALUE_FLAGS)
                reason = refuse_temporary("worktree", where / target[0]) if target else None
            elif rest[:1] == ["clone"]:
                reason = refuse_clone(positionals(rest[1:], CLONE_VALUE_FLAGS), where)
        elif name == "gh" and rest[:2] == ["repo", "clone"]:
            reason = refuse_clone(positionals(rest[2:], CLONE_VALUE_FLAGS), cwd)
        elif name == "gh" and rest[:2] == ["pr", "merge"] and not {"--help", "--disable-auto"} & set(rest):
            pull = positionals(rest[2:], MERGE_VALUE_FLAGS)
            reason = refuse_merge(cwd, pull[0] if pull else None, option(rest, "-R", "--repo"))
        elif name == "gh" and rest[:1] == ["api"]:
            for word in rest:
                if match := re.search(r"repos/([^/]+/[^/]+)/pulls/(\d+)/merge$", word):
                    reason = refuse_merge(cwd, match.group(2), match.group(1))
        if reason:
            return reason
    return None


def judge(payload: dict) -> str | None:
    call = payload.get("toolCall") or {}
    arguments = payload.get("tool_input") or payload.get("toolInput") or call.get("args") or {}
    tool = payload.get("tool_name") or payload.get("toolName") or call.get("name") or ""
    folders = payload.get("workspacePaths") or ["."]
    cwd = Path(arguments.get("Cwd") or arguments.get("cwd") or payload.get("cwd") or folders[0]).absolute()
    command = next((arguments[k] for k in COMMANDS if isinstance(arguments.get(k), str)), None)
    if tool == "apply_patch":
        paths = PATCH_FILE.findall(command or "")
    elif command is not None:
        return refuse_command(command, cwd)
    else:
        paths = [arguments[k] for k in EDIT_PATHS if isinstance(arguments.get(k), str)]
    for path in paths:
        if reason := refuse_edit(cwd / os.path.expanduser(path.strip())):
            return reason
    return None


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--hook", choices=("claude", "codex", "grok", "antigravity"), required=True)
    harness = parser.parse_args(argv).hook
    try:
        reason = judge(json.load(sys.stdin))
    except Exception as error:  # a fault here must not stop all work
        print(f"landing_guard: {type(error).__name__}: {error}", file=sys.stderr)
        reason = None
    if harness == "antigravity":
        print(json.dumps({"decision": "deny", "reason": reason} if reason else {}))
    elif reason:
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": reason,
        }}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
