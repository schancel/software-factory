# Harness: Antigravity

The installed `agy` 1.6.5 documents these controls in `agy --help`. None have been smoke-tested.

- **Lane.** `agy models` and `agy agents` list available models and agents. `--model`, `--effort` and `--agent` select the model, reasoning effort and agent for the current CLI session.
- **Start.** `--print` (`-p`, `--prompt`) runs one prompt non-interactively and prints the response. `--prompt-interactive` (`-i`) runs an initial prompt and continues interactively.
- **Resume.** `--conversation` (`-r`, `--resume`) resumes by conversation ID. `--continue` (`-c`) continues the most recent conversation.
- **Evidence.** `--output-format` selects `text`, `json` or `stream-json` in print mode. `agy usage` reports account quota usage.

No native lane mapping, fresh-worker invocation, resume mechanism or per-worker model/usage collector is verified in this kernel. Selecting a model configures that session. It does not establish which model ran every delegated task.

Run the static [harness preflight](capabilities.md) for explicit unknown coverage. If this installation exposes a documented native delegation mechanism, confirm it against the installed version and record its actual capabilities before using it. Do not copy Codex, Claude or Grok spawn syntax.

Until lane selection is confirmed, use a manually selected session in the official harness with the requested lane's consuming-repo configuration. Record the request, configured model (if known) and [execution evidence](../references/execution-evidence.md). Use `not_observed` if the native session does not expose the worker's actual model. Report unavailable delegated capabilities as limitations. Never silently count inherited work as a successful lane match.

For transfer to another harness, use the portable [lifecycle handoff](../references/lifecycle-handoffs.md) and reconcile ownership through the active tracker binding and [claims](../references/work-claims.md). The new session reads the exact candidate, contract, evidence and authorized next action. Do not import another vendor's credentials or conversation state.
