#!/usr/bin/env python3
"""Refuse a tool call that breaks a landing or commit-message rule.

1. No file edits in a repository's main checkout; work in a linked worktree.
   A repository with no remote is exempt: it has nowhere to open a pull request.
2. No worktrees or clones in a temporary directory.
3. No pull request merge until its checks have all finished and passed, on a
   branch that contains the latest commit of the branch it merges into.
4. No `gh pr merge --squash` without a non-empty `--body` / `--body-file`.
5. No `git commit -m` without a non-empty body after the subject line.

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
from urllib.parse import quote, urlsplit

EDIT_PATHS = ("file_path", "filePath", "path", "notebook_path", "target_file", "TargetFile", "Path")
COMMANDS = ("command", "CommandLine")
CLONE_FLAGS = {"-b", "--branch", "-o", "--origin", "--depth", "--reference", "-c", "--config", "-j", "--jobs", "-u",
               "--upload-pack", "--filter", "--separate-git-dir", "--template", "--shallow-since",
               "--upstream-remote-name"}
WORKTREE_FLAGS = {"-b", "-B", "--reason"}
GIT_FLAGS = {"-C", "-c", "--git-dir", "--work-tree", "--namespace"}
COMMIT_FLAGS = {
    "-m", "--message", "-F", "--file", "-C", "--reuse-message", "-c", "--reedit-message",
    "--fixup", "--squash", "-t", "--template", "--author", "--date", "--cleanup",
    "--pathspec-from-file", "--trailer",
}
COMMIT_EXEMPT = {
    "--fixup", "--squash", "--no-edit", "-F", "--file", "-C", "--reuse-message", "-c", "--reedit-message",
    "-h", "--help",
}
MERGE_FLAGS = {"-b", "--body", "-F", "--body-file", "-t", "--subject", "-A", "--author-email",
               "--match-head-commit", "-R", "--repo"}
API_FLAGS = {"-X", "--method", "-f", "--raw-field", "-F", "--field", "-H", "--header", "-q", "--jq", "-t",
             "--template", "--input", "--cache", "--hostname", "-p", "--preview"}
KEYWORDS = {"then", "do", "else", "if", "elif", "while", "until", "!", "{"}
WRAPPERS = {"command", "env", "time", "timeout", "nohup", "exec", "sudo"}
PATCH_FILE = re.compile(r"^\*\*\* (?:(?:Add|Update|Delete) File|Move to): (.+)$", re.M)
VARIABLE = re.compile(r"\$(?:(\w+)|\{(\w+)(?::?-([^}$`]*))?\})")
HEREDOC = re.compile(r"<<(-?)[ \t]*(?!\d)((?:'[^'\n]*'|\"[^\"\n]*\"|\\.|[^\s;&|()<>'\"\\])+)")
REDIRECT = re.compile(r"&>>?|<<<|>[>|&]?|<[>&]?")
UNKNOWN = "\0"  # stands for a shell value that cannot be worked out here


def git(cwd: Path, *args: str) -> str | None:
    result = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, timeout=10, check=False)
    return result.stdout.strip() if result.returncode == 0 else None


def refuse_edit(path: Path) -> str | None:
    folder = path.parent
    while not folder.is_dir():
        folder = folder.parent
    if git(folder, "check-ignore", "-q", str(path)) is not None:
        return None
    remote = git(folder, "remote")
    while outer := git(folder, "rev-parse", "--show-superproject-working-tree"):
        folder = Path(outer)  # a submodule belongs to the checkout that holds it
        remote = remote or git(folder, "remote")
    dirs = git(folder, "rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir", "--show-toplevel")
    if not dirs:
        return None
    git_dir, common_dir, top = dirs.splitlines()
    if git_dir != common_dir or not remote:
        return None
    return (
        f"{path} is in the main checkout of {top}. Make the change in a worktree instead: "
        f"git -C {shlex.quote(top)} worktree add -b <branch> .worktrees/<branch> origin/<default branch>, then edit it there."
    )


def refuse_temporary(kind: str, cwd: Path, word: str) -> str | None:
    target = cwd / word
    if UNKNOWN in str(target):  # judge the folder before the unknown part, if there is one
        known = "" if word.startswith(UNKNOWN) else str(target).split(UNKNOWN)[0]
        if "/" not in known:
            return None
        target = Path(known[:known.rindex("/") + 1])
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
    return refuse_temporary("clone", cwd, arguments[1] if len(arguments) > 1 else name)


def refuse_behind(url: str, base: str, head: str) -> str | None:
    """Checks that passed without the base branch's latest commits did not test what the merge produces."""
    site = urlsplit(url)
    repo = "/".join(site.path.split("/")[1:3])
    command = ["gh", "api", "--hostname", site.netloc, f"repos/{repo}/compare/{quote(base, safe='')}...{head}",
               "--jq", ".behind_by"]
    try:  # with the 20 seconds above, this stays inside the hook's own 30
        result = subprocess.run(command, capture_output=True, text=True, timeout=8, check=False)
        behind = int(result.stdout) if result.returncode == 0 else None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        behind = None
    if behind is None:
        return (
            f"Merge refused: could not read whether {url} contains the latest {base}. "
            f"Run `{shlex.join(command)}` and resolve the error first."
        )
    if behind == 0:
        return None
    return (
        f"Merge refused: {url} is {behind} commit(s) behind {base}, so its checks did not test the code this merge would "
        f"produce. Run `gh pr update-branch {url}`, or merge {base} into the branch and push, then merge once the new "
        "checks pass."
    )


def refuse_merge(cwd: Path, pull: str | None, repo: str | None) -> str | None:
    known = repo or "://" in (pull or "")
    if UNKNOWN in f"{pull}{repo}" or (UNKNOWN in str(cwd) and not known):
        return (
            "Merge refused: this guard cannot tell which pull request the command means, because a value is computed "
            "in the shell. Run it again with the number and repository written out: gh pr merge <number> -R <owner>/<repo>."
        )
    command = ["gh", "pr", "view", *([pull] if pull else []), *(["-R", repo] if repo else []),
               "--json", "url,statusCheckRollup,baseRefName,headRefOid"]
    try:
        result = subprocess.run(command, cwd=None if known else cwd, capture_output=True, text=True, timeout=20, check=False)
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
    bad, passed = [], False
    for check in checks:
        state = (check.get("conclusion") or check.get("state") or check.get("status") or "unknown").upper()
        passed = passed or state == "SUCCESS"
        if state not in {"SUCCESS", "SKIPPED", "NEUTRAL"}:  # a check can skip a change it does not apply to
            bad.append(f"{check.get('name') or check.get('context')}: {state.lower()}")
    if not bad and passed:
        return refuse_behind(view["url"], view["baseRefName"], view["headRefOid"])
    bad = bad or ["every check was skipped or neutral"]
    return (
        f"Merge refused: {view['url']} has checks that have not passed ({', '.join(bad[:6])}). Wait for running checks. "
        "For a failed or cancelled one, or when nothing ran, read its log and fix the cause in the code, the test or the pipeline. "
        "Do not rerun until it passes, weaken the check, or merge another way."
    )


def refuse_squash_body(options: dict[str, str]) -> str | None:
    if any((options.get(flag) or "").strip() for flag in ("-b", "--body", "-F", "--body-file")):
        return None
    return (
        "Merge refused: `gh pr merge --squash` requires a non-empty commit body. "
        "Pass `--body` or `--body-file` with the rationale (why, what changed, how verified)."
    )


def refuse_commit(words: list[str]) -> str | None:
    _, entries = parse_entries(words, COMMIT_FLAGS)
    flags = {flag for flag, _ in entries}
    if flags & COMMIT_EXEMPT:
        return None
    messages = [value for flag, value in entries if flag in {"-m", "--message"}]
    if not messages or any(UNKNOWN in message for message in messages):
        return None
    combined = "\n\n".join(messages).lstrip("\r\n")
    _, _, body = combined.partition("\n")
    if body.strip():
        return None
    return (
        "Commit refused: commit message has no body after the subject line. "
        "Include a commit body explaining why and what changed (e.g., pass a second `-m` or a multi-line message)."
    )


def parse_entries(words: list[str], value_flags: set[str]) -> tuple[list[str], list[tuple[str, str]]]:
    """Split arguments into positionals and (flag, value) pairs, reading -Xvalue, bundles and --name=value."""
    found, entries, rest = [], [], list(words)
    while rest:
        word = rest.pop(0)
        if word == "--":
            return found + rest, entries
        if word.startswith("--"):
            name, equals, value = word.partition("=")
            entries.append((name, value if equals else rest.pop(0) if name in value_flags and rest else ""))
        elif word.startswith("-") and len(word) > 1:
            for index, letter in enumerate(word[1:], 2):
                flag = f"-{letter}"
                if flag in value_flags:
                    entries.append((flag, word[index:].removeprefix("=") or (rest.pop(0) if rest else "")))
                    break
                entries.append((flag, ""))
        else:
            found.append(word)
    return found, entries


def parse(words: list[str], value_flags: set[str]) -> tuple[list[str], dict[str, str]]:
    found, entries = parse_entries(words, value_flags)
    return found, dict(entries)


class Shell:
    """Follows a shell line closely enough to know each command's words and directory."""

    def __init__(self, cwd: Path) -> None:
        self.cwd, self.previous = cwd, cwd
        self.variables = dict(os.environ)
        self.outer: list[Path] = []
        self.cases = 0

    def variable(self, match: re.Match) -> str:
        value = self.variables.get(match.group(1) or match.group(2))
        return value or (UNKNOWN if match.group(3) is None else match.group(3))

    def substitute(self, command: str) -> str:
        words = command.split()
        if words[:1] == ["mktemp"] and set(words[1:]) <= {"-d"}:
            return f"{tempfile.gettempdir()}/mktemp"
        if words == ["git", "rev-parse", "--show-toplevel"] and UNKNOWN not in str(self.cwd):
            return git(self.cwd, "rev-parse", "--show-toplevel") or UNKNOWN
        return UNKNOWN

    def run(self, text: str) -> str | None:
        """Walk the text; return the first refusal."""
        return self.walk(text, 0, False)[0]

    def walk(self, text: str, i: int, inside: bool) -> tuple[str | None, int]:
        """Walk from i; inside a command substitution, stop at the bracket that closes it."""
        words: list[str] = []
        word: str | None = None
        quoted = False  # inside double quotes
        target = False  # the next word belongs to a redirection
        ends: list[tuple[str, bool]] = []  # heredoc terminators awaiting the next newline
        while i < len(text):
            char = text[i]
            if char == "\\":
                if text[i + 1:i + 2] != "\n":
                    word = (word or "") + text[i + 1:i + 2]
                i += 2
            elif char == '"':
                quoted, word, i = not quoted, word or "", i + 1
            elif char == "`" or text.startswith("$(", i):
                shell = Shell(self.cwd)
                shell.variables = dict(self.variables)
                if char == "`":
                    start, end = i + 1, text.find("`", i + 1)
                    end = len(text) if end < 0 else end
                    reason = shell.run(text[start:end])
                else:
                    start = i + 2
                    reason, end = shell.walk(text, start, True)
                if reason:
                    return reason, end
                word, i = (word or "") + self.substitute(text[start:end]), end + 1
            elif char == "$":
                match = VARIABLE.match(text, i)
                word = (word or "") + (self.variable(match) if match else UNKNOWN)
                i = match.end() if match else i + 1
            elif quoted:
                word, i = (word or "") + char, i + 1
            elif char == "'":
                end = text.find("'", i + 1)
                end = len(text) if end < 0 else end
                word, i = (word or "") + text[i + 1:end], end + 1
            elif char == "#" and word is None:
                end = text.find("\n", i)
                i = len(text) if end < 0 else end
            elif not text.startswith("<<<", i) and (match := HEREDOC.match(text, i)):
                ends.append((re.sub(r"['\"\\]", "", match.group(2)), bool(match.group(1))))
                i = match.end()
            elif match := REDIRECT.match(text, i):
                if word is not None and not word.isdigit() and not target:
                    words.append(word)
                word, target, i = None, True, match.end()
            elif char in " \t\r;&|()\n":
                if word is not None:
                    if not target:
                        words.append(word)
                    word, target = None, False
                i += 1
                if char in " \t\r":
                    continue
                before = self.cwd
                if reason := self.command(words):
                    return reason, i
                words, target = [], False
                if char in "|&" and char not in (text[i - 2:i - 1], text[i:i + 1]):
                    self.cwd = before  # a pipeline or background job has its own directory
                elif char == "(":
                    self.outer.append(self.cwd)
                elif char == ")" and self.outer:
                    self.cwd = self.outer.pop()
                elif char == ")" and inside and not self.cases:
                    return None, i - 1
                elif char == "\n":
                    for end_word, tabs in ends:
                        # Some shells accept the closing bracket of $( ) on the terminator's own line.
                        tail = r"[ \r]*(?=\)|$)" if inside else r"[ \r]*$"
                        close = re.compile(rf"^{'	*' if tabs else ''}{re.escape(end_word)}{tail}", re.M).search(text, i)
                        i = close.end() if close else len(text)
                    ends = []
            else:
                if char == "~" and word is None and re.match(r"~(?=[/\s;&|)]|$)", text[i:i + 2]):
                    char = str(Path.home())
                word, i = (word or "") + char, i + 1
        if word is not None and not target:
            words.append(word)
        return self.command(words), i

    def command(self, words: list[str]) -> str | None:
        variables, words = dict(self.variables), list(words)
        if words[:1] in (["case"], ["esac"]):
            self.cases += 1 if words[0] == "case" else -1
        if words[:2] == ["command", "-v"]:
            return None
        while words:
            if match := re.fullmatch(r"(\w+)=(.*)", words[0], re.S):
                variables[match.group(1)] = match.group(2)
            elif words[0] in WRAPPERS:
                wrapper = words.pop(0)
                while words and words[0].startswith("-"):
                    if words.pop(0) in {"-u", "-k", "-s"} and words:
                        words.pop(0)
                if wrapper == "timeout" and words:
                    words.pop(0)
                continue
            elif words[0] not in KEYWORDS:
                break
            words.pop(0)
        if not words:
            self.variables = variables
            return None
        name, rest = os.path.basename(words[0]), words[1:]
        if name == "export":
            self.variables.update(word.split("=", 1) for word in rest if "=" in word)
        elif name in {"for", "read", "select"}:
            for word in rest[:1] if name != "read" else rest:
                self.variables[word] = UNKNOWN
        elif name in {"cd", "pushd", "popd"}:
            target = next((word for word in rest if word == "-" or not word.startswith("-")), None)
            back = target == "-" or name == "popd"
            new = self.previous if back else self.cwd / target if target else Path.home()
            if (target or "").startswith(UNKNOWN):
                new = Path(UNKNOWN)
            self.previous, self.cwd = self.cwd, new
        elif name == "git":
            return self.git(rest)
        elif name == "gh":
            return self.gh(rest, variables.get("GH_REPO"))
        return None

    def git(self, words: list[str]) -> str | None:
        where = self.cwd
        while words and words[0].startswith("-"):
            if words[0] == "-C" and len(words) > 1:
                where = where / words[1]
            words = words[2:] if words[0] in GIT_FLAGS else words[1:]
        if words[:2] == ["worktree", "add"]:
            target, _ = parse(words[2:], WORKTREE_FLAGS)
            return refuse_temporary("worktree", where, target[0]) if target else None
        if words[:1] == ["clone"]:
            return refuse_clone(parse(words[1:], CLONE_FLAGS)[0], where)
        if words[:1] == ["commit"]:
            return refuse_commit(words[1:])
        return None

    def gh(self, words: list[str], repo: str | None) -> str | None:
        while words and words[0].startswith("-R") or words[:1] == ["--repo"]:
            _, options = parse(words[:2], MERGE_FLAGS)
            repo = options.get("-R") or options.get("--repo")
            words = words[1 if len(words[0]) > 2 and words[0] != "--repo" else 2:]
        if words[:1] == ["repo"]:
            found, _ = parse(words[:words.index("--")] if "--" in words else words, CLONE_FLAGS)
            return refuse_clone(found[2:], self.cwd) if found[:2] == ["repo", "clone"] else None
        if words[:1] == ["pr"]:
            found, options = parse(words, MERGE_FLAGS)
            if found[:2] != ["pr", "merge"] or {"-h", "--help", "--disable-auto"} & set(options):
                return None
            pull = found[2] if len(found) > 2 else None
            reason = refuse_merge(self.cwd, pull, options.get("-R") or options.get("--repo") or repo)
            if reason:
                return reason
            if {"-s", "--squash"} & set(options):
                return refuse_squash_body(options)
            return None
        if words[:1] == ["api"]:
            found, options = parse(words, API_FLAGS)
            method = options.get("-X") or options.get("--method") or ""
            match = re.search(r"repos/([^/]+/[^/]+)/pulls/([^/]+)/merge$", found[1]) if len(found) > 1 else None
            if match and method.upper() == "PUT":
                named = match.group(1)
                return refuse_merge(self.cwd, match.group(2), repo if "{" in named else named)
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
        return Shell(cwd).run(command)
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
