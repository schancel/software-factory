# Landing guard

`.agents/scripts/landing_guard.py` runs before a tool call and refuses:

- editing a file in a repository's main checkout, unless git ignores that file or the repository has no remote and so no pull requests;
- creating a worktree or a clone in a temporary directory;
- merging a pull request while its checks are missing, unfinished or not successful. A skipped check is accepted when another check passed, because some checks do not apply to every change;
- merging a pull request that is behind the branch it merges into, because its checks did not test the result of the merge. `gh pr update-branch <number>` brings it up to date and starts new checks;
- squash-merging (`gh pr merge --squash` / `-s`) without a non-empty `--body` (`-b`) or `--body-file` (`-F`);
- committing with `git commit -m` / `--message` without a non-empty body after the subject line (unless using `--fixup`, `--squash`, `--no-edit`, `-F`/`--file`, `-C`/`--reuse-message`, or `-c`/`--reedit-message`).

When no check has reported, the refusal makes repairing the repository's pull request testing part of the task. Set `LANDING_GUARD_CI_HELP` in the hook command to name a working example to copy.

It is optional and installed per user, because it refuses work. It sees edit tools and plainly written commands. It does not see a file written by a shell command or a merge run inside a script, `bash -c` or a GraphQL call, so the written rules still apply. If the guard itself fails, the call goes ahead.

## Install

Use the files and format in [repository status](repo-status.md#run-it-automatically), with the event `PreToolUse` and this command, where `HARNESS` is `claude`, `codex` or `grok`:

```json
{"hooks": {"PreToolUse": [{"matcher": "Bash|Edit|Write|NotebookEdit", "hooks": [
  {"type": "command", "command": "python3 KERNEL/.agents/scripts/landing_guard.py --hook HARNESS", "timeout": 30}
]}]}}
```

Codex also needs `apply_patch` in the matcher. Grok Build runs Claude Code's hooks, so one entry there covers both.

Antigravity has its own tool names and shape, in `~/.gemini/config/hooks.json`:

```json
{"landing-guard": {"PreToolUse": [{"matcher": "run_command|edit_file|write_to_file|replace_file_content|multi_replace_file_content", "hooks": [
  {"command": "python3 KERNEL/.agents/scripts/landing_guard.py --hook antigravity", "timeout": 30}
]}]}}
```

That one has not been tried in a live session: its documentation requires a decision in every reply and does not say what an empty one does. Check that ordinary commands keep their usual permission prompts before relying on it.
