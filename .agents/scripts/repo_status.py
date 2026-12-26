#!/usr/bin/env python3
"""Print a short health report for the repository containing the current directory.

Default-branch builds, open pull requests, the main checkout, and worktrees
whose pull request has merged. Read-only: it changes nothing and always exits 0,
so it can run from a session-start hook. A source it cannot read is reported as
"not checked", never as healthy.

GitHub is read through `gh`. TeamCity is read when TEAMCITY_URL and
TEAMCITY_TOKEN are set; every job attached to the repository is covered.

--hook <harness> reads that harness's hook JSON on stdin and prints its reply.
Grok Build and Antigravity give the model no session-start output, so there the
report goes out once per session from an event that fires repeatedly.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

TIMEOUT = 12
QUEUE_HOURS = 1
BAD_CHECKS = {"FAILURE", "ERROR", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE"}
BUILD_FIELDS = (
    "count,buildType(id,name,projectName,paused,builds($locator(branch:(default:true),"
    "defaultFilter:false,personal:false,state:any,count:5),build(number,state,status,"
    "statusText,queuedDate,finishDate,canceledInfo(timestamp),webUrl)))"
)


class Unavailable(Exception):
    pass


def run(*args: str, cwd: Path, stdin: str = "") -> str:
    try:
        result = subprocess.run(
            args, cwd=cwd, input=stdin, capture_output=True, text=True, timeout=TIMEOUT, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise Unavailable(f"{args[0]}: {type(error).__name__}") from error
    if result.returncode != 0:
        detail = result.stderr.strip().splitlines()
        raise Unavailable(f"{args[0]}: {detail[0][:120] if detail else 'failed'}")
    return result.stdout


def shorten(names: list[str]) -> str:
    return " ".join(names[:8]) + (f" and {len(names) - 8} more" if len(names) > 8 else "")


def github_slug(url: str) -> str | None:
    match = re.search(r"github\.com(?::\d+)?[:/]([^/\s]+/[^/\s]+?)(?:\.git)?/?$", url.strip())
    return match.group(1) if match else None


def hours_since(stamp: str) -> float:
    then = datetime.strptime(stamp, "%Y%m%dT%H%M%S%z")
    return (datetime.now(timezone.utc) - then).total_seconds() / 3600


def judge_job(job: dict) -> tuple[str, str]:
    """Return (state, line) from a job's builds, newest first."""
    builds = (job.get("builds") or {}).get("build") or []
    name = f"{job.get('projectName', '')} / {job['name']}"
    if job.get("paused"):
        return "paused", name
    if not builds:
        return "never", name
    pending = [b for b in builds if b["state"] != "finished"]
    finished = [b for b in builds if b["state"] == "finished"]
    for build in pending:
        if build["state"] == "queued" and hours_since(build["queuedDate"]) >= QUEUE_HOURS:
            return "bad", f"QUEUED {hours_since(build['queuedDate']):.0f}h  {name}  {build.get('webUrl', '')}"
    if finished:
        last = finished[0]
        canceled = bool(last.get("canceledInfo"))
        if canceled or last.get("status") != "SUCCESS":
            word = "CANCELLED" if canceled else "RED"
            text = " ".join((last.get("statusText") or "").split())[:100]
            newer = " (newer build pending)" if pending else ""
            return "bad", f"{word}{newer}  {name} #{last.get('number', '?')}: {text}  {last.get('webUrl', '')}"
    return ("pending" if pending else "green"), name


def teamcity_lines(slug: str) -> list[str]:
    base, token = os.environ.get("TEAMCITY_URL"), os.environ.get("TEAMCITY_TOKEN")
    if not base:
        return []
    if not token:
        return ["builds: not checked (TEAMCITY_TOKEN is not set)"]
    query = urllib.parse.urlencode({
        "locator": f"vcsRoot:(property:(name:url,value:{slug}.git,matchType:ends-with)),count:200",
        "fields": BUILD_FIELDS,
    })
    # curl uses the system's certificates; the token goes in on stdin, not in the arguments.
    config = f'header = "Authorization: Bearer {token}"\nheader = "Accept: application/json"\n'
    try:
        jobs = json.loads(run(
            "curl", "-fsS", "--max-time", str(TIMEOUT), "-K", "-",
            f"{base.rstrip('/')}/app/rest/buildTypes?{query}", cwd=Path.cwd(), stdin=config,
        )).get("buildType") or []
    except (Unavailable, ValueError) as error:
        return [f"builds: not checked (TeamCity {error})"]
    if not jobs:
        return ["builds: no TeamCity job uses this repository"]
    judged = [judge_job(job) for job in jobs]
    counts = {s: sum(1 for state, _ in judged if state == s) for s in ("green", "pending", "bad", "paused", "never")}
    labels = {"green": "green", "pending": "queued or running", "bad": "BROKEN", "paused": "paused", "never": "no default-branch build"}
    summary = ", ".join(f"{n} {labels[s]}" for s, n in counts.items() if n)
    return [f"builds: {summary}"] + [f"  {line}" for state, line in judged if state == "bad"]


def check_state(rollup: list[dict]) -> str:
    states = {(c.get("conclusion") or c.get("state") or c.get("status") or "").upper() for c in rollup}
    if not states:
        return "without checks"
    if states & BAD_CHECKS:
        return "failing"
    return "green" if states <= {"SUCCESS", "NEUTRAL", "SKIPPED"} else "pending"


def pull_request_lines(slug: str, root: Path) -> list[str]:
    try:
        pulls = json.loads(run(
            "gh", "pr", "list", "-R", slug, "--limit", "50",
            "--json", "number,isDraft,statusCheckRollup", cwd=root,
        ))
    except (Unavailable, ValueError) as error:
        return [f"pull requests: not checked ({error})"]
    groups: dict[str, list[str]] = {}
    for pull in pulls:
        state = "draft" if pull["isDraft"] else check_state(pull.get("statusCheckRollup") or [])
        groups.setdefault(state, []).append(f"#{pull['number']}")
    if not groups:
        return ["pull requests: none open"]
    return ["pull requests: " + "; ".join(f"{len(n)} {s} ({shorten(n)})" for s, n in sorted(groups.items()))]


def parse_worktrees(porcelain: str) -> list[dict[str, str]]:
    trees = []
    for block in porcelain.strip().split("\n\n"):
        trees.append(dict(line.partition(" ")[::2] for line in block.splitlines()))
    return trees


def worktree_lines(slug: str | None, root: Path, trees: list[dict[str, str]]) -> list[str]:
    linked = trees[1:]
    if not linked:
        return []
    line = f"worktrees: {len(linked)}"
    if not slug:
        return [line]
    try:
        merged = {p["headRefOid"] for p in json.loads(run(
            "gh", "pr", "list", "-R", slug, "--state", "merged", "--limit", "200",
            "--json", "headRefOid", cwd=root,
        ))}
    except (Unavailable, ValueError) as error:
        return [f"{line}; merged ones not checked ({error})"]
    done = []
    for tree in linked:
        path = Path(tree["worktree"])
        if tree.get("HEAD") not in merged or not path.is_dir():
            continue
        try:
            if not run("git", "status", "--porcelain", cwd=path).strip():
                done.append(path.name)
        except Unavailable:
            continue
    if done:
        line += f"; {len(done)} merged and clean, ready to remove by their owner: {shorten(done)}"
    return [line]


def checkout_line(main: Path, default: str) -> str:
    try:
        branch = run("git", "branch", "--show-current", cwd=main).strip() or "detached HEAD"
        dirty = len(run("git", "status", "--porcelain", cwd=main).splitlines())
    except Unavailable as error:
        return f"main checkout: not checked ({error})"
    notes = [f"on {branch}" + ("" if branch == default else f", expected {default}")]
    notes.append(f"{dirty} uncommitted paths" if dirty else "clean")
    try:
        local = run("git", "rev-parse", "HEAD", cwd=main).strip()
        remote = run("git", "ls-remote", "origin", f"refs/heads/{default}", cwd=main).split()
        if branch == default and remote:
            notes.append("current" if remote[0] == local else f"differs from origin/{default}")
    except Unavailable:
        notes.append("remote not checked")
    return "main checkout: " + ", ".join(notes)


def report(cwd: Path) -> str:
    """The report, or an empty string outside a git repository."""
    try:
        trees = parse_worktrees(run("git", "worktree", "list", "--porcelain", cwd=cwd))
    except Unavailable:
        return ""
    main = Path(trees[0]["worktree"])
    if "bare" in trees[0] or not main.is_dir():
        return ""
    try:
        slug = github_slug(run("git", "remote", "get-url", "origin", cwd=main))
    except Unavailable:
        slug = None
    try:
        default = run("git", "symbolic-ref", "--short", "refs/remotes/origin/HEAD", cwd=main).strip().partition("/")[2]
    except Unavailable:
        default = "main"
    with ThreadPoolExecutor() as pool:
        parts = [pool.submit(lambda: [checkout_line(main, default)])]
        if slug:
            parts.append(pool.submit(teamcity_lines, slug))
            parts.append(pool.submit(pull_request_lines, slug, main))
        parts.append(pool.submit(worktree_lines, slug, main, trees))
        lines = [line for part in parts for line in part.result()]
    return "\n".join([f"Repository status: {slug or main.name} ({default})", *lines])


def first_call(session: object) -> bool:
    """True once per session. An unusable marker directory means no report."""
    if not isinstance(session, str) or not session:
        return False
    cache = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    name = hashlib.sha256(session.encode()).hexdigest()
    try:
        folder = cache / "software-factory" / "repo-status"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / name).touch(exist_ok=False)
    except OSError:
        return False
    return True


def hook_reply(harness: str, payload: dict) -> dict:
    if harness == "antigravity":
        folders = payload.get("workspacePaths") or []
        if not folders or not first_call(payload.get("conversationId")):
            return {}
        text = report(Path(folders[0]))
        return {"injectSteps": [{"ephemeralMessage": text}]} if text else {}
    event = "SessionStart"
    if harness == "grok":
        event = "PreToolUse"
        if not first_call(payload.get("sessionId")):
            return {}
    elif "hookEventName" in payload:
        # Grok Build also runs Claude Code's hooks but drops this event's output.
        return {}
    text = report(Path(payload.get("cwd") or "."))
    return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}} if text else {}


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--hook", choices=("claude", "codex", "grok", "antigravity"))
    args = parser.parse_args(argv)
    if not args.hook:
        print(report(Path.cwd()) or "not a git repository")
        return 0
    try:
        payload = json.load(sys.stdin)
    except ValueError:
        payload = {}
    print(json.dumps(hook_reply(args.hook, payload if isinstance(payload, dict) else {})))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
