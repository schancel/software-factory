# Repository status

`.agents/scripts/repo_status.py` reports the health of the repository it runs in: default-branch builds, open pull requests by check state, the main checkout, and clean worktrees whose pull request has merged. In a folder that holds several repositories, it lists every broken default-branch build on the TeamCity server and the user's pull requests with failing checks instead. It is read-only. A source it cannot read is printed as "not checked", which is not a pass.

A broken build in the report is a lead. Open its log before acting. A worktree listed as ready to remove still belongs to its claimant; follow [work claims](work-claims.md).

GitHub is read through `gh`. For TeamCity, set `TEAMCITY_URL` and `TEAMCITY_TOKEN`; every job attached to the repository is covered. A build queued for an hour or more counts as broken.

## Run it automatically

Install it once per machine, in each harness's user-level hooks, pointing at one checkout of this kernel. `KERNEL` below is that checkout's absolute path. Outside a repository or such a folder it adds nothing.

| Harness | File | Event | Argument |
|---|---|---|---|
| Claude Code | `~/.claude/settings.json` | `SessionStart` | `--hook claude` |
| Codex | `~/.codex/hooks.json` | `SessionStart` | `--hook codex` |
| Grok Build | `~/.grok/hooks/repo-status.json` | `PreToolUse` | `--hook grok` |
| Antigravity | `~/.gemini/config/hooks.json` | `PreInvocation` | `--hook antigravity` |

Claude Code, Codex and Grok Build share one shape:

```json
{"hooks": {"SessionStart": [{"hooks": [
  {"type": "command", "command": "python3 KERNEL/.agents/scripts/repo_status.py --hook claude", "timeout": 30}
]}]}}
```

Antigravity names each hook and lists handlers directly:

```json
{"repo-status": {"PreInvocation": [
  {"command": "python3 KERNEL/.agents/scripts/repo_status.py --hook antigravity", "timeout": 30}
]}}
```

Codex skips a new or changed hook until it is trusted with `/hooks`. Grok Build runs it only in trusted folders, and also runs Claude Code's hooks, where the script stays silent.
