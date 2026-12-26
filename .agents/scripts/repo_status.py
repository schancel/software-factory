#!/usr/bin/env python3
"""Print a short health report for the repository containing the current directory.

In a folder that holds several repositories, print every broken build and the
user's pull requests with failing checks instead.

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
import shlex
import subprocess
import sys
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

TIMEOUT = 12
BUDGET = 20  # whole report, under the 30-second hook timeout
DEADLINE = time.monotonic() + BUDGET
QUEUE_HOURS = 1
BAD_CHECKS = {"FAILURE", "ERROR", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE"}
BUILD_FIELDS = (
    "count,buildType(id,name,projectName,paused,builds($locator(branch:(default:true),"
    "defaultFilter:false,personal:false,state:any,count:10),build(number,state,status,"
    "statusText,queuedDate,finishDate,canceledInfo(timestamp),webUrl)))"
)


class Unavailable(Exception):
    pass


def run(*args: str, cwd: Path, stdin: str = "") -> str:
    remaining = DEADLINE - time.monotonic()
    if remaining <= 0:
        raise Unavailable("out of time")
    try:
        # Without optional locks git leaves the index alone; without a terminal nothing can prompt.
        result = subprocess.run(
            args, cwd=cwd, input=stdin, capture_output=True, text=True, check=False,
            timeout=min(TIMEOUT, remaining), start_new_session=True,
            env={**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"},
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise Unavailable(f"{args[0]}: {type(error).__name__}") from error
    if result.returncode != 0:
        detail = result.stderr.strip().splitlines()
        raise Unavailable(f"{args[0]}: {detail[0][:120] if detail else 'failed'}")
    return result.stdout


def uncommitted(path: Path) -> int:
    return len(run("git", "status", "--porcelain", "--untracked-files=normal", cwd=path).splitlines())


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
        if build["state"] == "running" and build.get("status") == "FAILURE":
            return "bad", f"FAILING NOW  {name} #{build.get('number', '?')}  {build.get('webUrl', '')}"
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


def teamcity_lines(slug: str | None) -> list[str]:
    """Builds of one repository, or of every job on the server when slug is None."""
    base, token = os.environ.get("TEAMCITY_URL"), os.environ.get("TEAMCITY_TOKEN")
    if not base:
        return []
    if not token:
        return ["builds: not checked (TEAMCITY_TOKEN is not set)"]
    query = urllib.parse.urlencode({
        "locator": f"vcsRoot:(property:(name:url,value:{slug}.git,matchType:ends-with)),count:200" if slug else "count:500",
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
    broken = [line for state, line in judged if state == "bad"]
    causes = [line for line in broken if "Snapshot dependenc" not in line]
    if causes and len(causes) < len(broken):  # keep every name: the dependency may be another repository's or green again
        names = [job["name"] for job, (state, line) in zip(jobs, judged) if state == "bad" and line not in causes]
        causes.append(f"{len(names)} more stopped by a build they depend on: {'; '.join(names)}")
    return [f"builds: {summary}"] + [f"  {line}" for line in causes or broken]


def check_state(rollup: list[dict]) -> str:
    states = {(c.get("conclusion") or c.get("state") or c.get("status") or "").upper() for c in rollup}
    if not states:
        return "without checks"
    if states & BAD_CHECKS:
        return "failing"
    if not states <= {"SUCCESS", "NEUTRAL", "SKIPPED"}:
        return "pending"
    return "green" if "SUCCESS" in states else "with only skipped checks"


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


def failing_pull_request_lines(cwd: Path) -> list[str]:
    try:
        pulls = json.loads(run(
            "gh", "search", "prs", "--author=@me", "--state=open", "--checks=failure", "--limit", "50",
            "--json", "number,repository", cwd=cwd,
        ))
    except (Unavailable, ValueError) as error:
        return [f"your pull requests: not checked ({error})"]
    names = [f"{pull['repository']['nameWithOwner']}#{pull['number']}" for pull in pulls]
    return [f"your pull requests with failing checks: {len(names)}" + (f" ({shorten(names)})" if names else "")]


def workspace_report(folder: Path) -> str:
    """The report for a folder holding several repositories, or an empty string."""
    try:
        count = sum(1 for child in folder.iterdir() if (child / ".git").exists())
    except OSError:
        return ""
    if count < 2:
        return ""
    with ThreadPoolExecutor() as pool:
        builds, pulls = pool.submit(teamcity_lines, None), pool.submit(failing_pull_request_lines, folder)
        lines = [*(builds.result() or ["builds: not checked (TEAMCITY_URL is not set)"]), *pulls.result()]
    script = shlex.quote(str(Path(__file__).resolve()))
    return "\n".join([
        f"Workspace status: {folder.name}, {count} repositories", *lines,
        f"Before working in one of them, run this inside it: python3 {script}",
    ])


def parse_worktrees(porcelain: str) -> list[dict[str, str]]:
    trees = []
    for block in porcelain.strip().split("\n\n"):
        trees.append(dict(line.partition(" ")[::2] for line in block.splitlines()))
    return trees


def worktree_lines(slug: str | None, root: Path, trees: list[dict[str, str]], default: str) -> list[str]:
    linked = trees[1:]
    if not linked:
        return []
    line = f"worktrees: {len(linked)}"
    if not slug:
        return [f"{line}; merged ones not checked (origin is not on GitHub)"]
    try:
        merged = {(f"refs/heads/{p['headRefName']}", p["headRefOid"]) for p in json.loads(run(
            "gh", "pr", "list", "-R", slug, "--state", "merged", "--base", default, "--limit", "200",
            "--json", "headRefName,headRefOid", cwd=root,
        ))}
    except (Unavailable, ValueError) as error:
        return [f"{line}; merged ones not checked ({error})"]
    done, unread = [], []
    for tree in linked:
        path = Path(tree["worktree"])
        if (tree.get("branch"), tree.get("HEAD")) not in merged or "locked" in tree or not path.is_dir():
            continue
        try:
            if not uncommitted(path):
                done.append(path.name)
        except Unavailable:
            unread.append(path.name)
    if done:
        line += f"; {len(done)} merged and clean, ready to remove by their owner: {shorten(done)}"
    if unread:
        line += f"; {len(unread)} merged but not checked: {shorten(unread)}"
    return [line]


def checkout_line(main: Path, default: str) -> str:
    try:
        branch = run("git", "branch", "--show-current", cwd=main).strip() or "detached HEAD"
        dirty = uncommitted(main)
    except Unavailable as error:
        return f"main checkout: not checked ({error})"
    notes = [f"on {branch}" + ("" if branch == default else f", expected {default}")]
    notes.append(f"{dirty} uncommitted paths" if dirty else "clean")
    if branch == default:
        try:
            local = run("git", "rev-parse", "HEAD", cwd=main).strip()
            remote = run("git", "ls-remote", "origin", f"refs/heads/{default}", cwd=main).split()
            notes.append("current" if remote[:1] == [local] else f"differs from origin/{default}")
        except Unavailable:
            notes.append("remote not checked")
    return "main checkout: " + ", ".join(notes)


def default_branch(root: Path) -> str:
    try:
        return run("git", "symbolic-ref", "--short", "refs/remotes/origin/HEAD", cwd=root).strip().partition("/")[2]
    except Unavailable:
        pass
    try:
        match = re.search(r"^ref: refs/heads/(\S+)", run("git", "ls-remote", "--symref", "origin", "HEAD", cwd=root))
    except Unavailable:
        match = None
    return match.group(1) if match else "main"


def report(cwd: Path) -> str:
    """The report, or an empty string outside a git repository."""
    try:
        trees = parse_worktrees(run("git", "worktree", "list", "--porcelain", cwd=cwd))
    except Unavailable as error:
        if "not a git repository" in str(error):
            return workspace_report(cwd)
        return f"Repository status: not checked ({error})"
    bare = "bare" in trees[0]
    root = cwd if bare else Path(trees[0]["worktree"])
    try:
        slug = github_slug(run("git", "remote", "get-url", "origin", cwd=root))
    except Unavailable:
        slug = None
        if workspace := workspace_report(root):
            return workspace
    default = default_branch(root)
    with ThreadPoolExecutor() as pool:
        parts = [] if bare else [pool.submit(lambda: [checkout_line(root, default)])]
        if slug:
            parts.append(pool.submit(teamcity_lines, slug))
            parts.append(pool.submit(pull_request_lines, slug, root))
        else:
            parts.append(pool.submit(lambda: ["builds and pull requests: not checked (origin is not on GitHub)"]))
        parts.append(pool.submit(worktree_lines, slug, root, trees, default))
        lines = [line for part in parts for line in part.result()]
    return "\n".join([f"Repository status: {slug or root.name} ({default})", *lines])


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
    try:
        reply = hook_reply(args.hook, payload if isinstance(payload, dict) else {})
    except Exception as error:  # a report must never break the session it opens
        print(f"repo_status: {type(error).__name__}: {error}", file=sys.stderr)
        reply = {}
    print(json.dumps(reply))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
