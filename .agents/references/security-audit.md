# Security audit

`.agents/scripts/security_audit.py` runs several agent CLIs over a codebase and keeps apart what they say from what a script confirmed. It reports. It does not edit a repository, open issues or merge.

1. **Hunt.** The code is cut into slices. Every hunter reads every slice alone, in a read-only export of one commit.
2. **Merge.** Reports with one cause become one finding. The script checks that none is lost.
3. **Refute.** A reviewer, from another harness than the finder where possible, tries to prove the finding wrong and must cite the lines that stop the attack.
4. **Prove.** An agent writes `poc.sh` and `fix.diff`. The script runs the proof itself, without network: it must show the bug on the source and stop showing it with the fix. An agent's word never makes a finding PROVEN.
5. **Score.** `run --seeded` plants known bugs in a copy and counts which are found. Without that number an empty report says little.

A model that declines a job, or fails it, is listed under NOT COVERED. Do not reword a prompt to get past a refusal: use another harness.

## Adding a codebase

Write a `target.json` in a private directory, because findings are written beside it. Never put a target's findings in a public repository before they are fixed.

```json
{
  "name": "Example",
  "sources": [{"repo": "~/src/example", "ref": "origin/main", "paths": ["src", "docs/spec.md"]}],
  "auto": [{"globs": ["src/**/*.go"], "exclude": ["src/**/*_test.go"], "lines": 700, "focus": "input handling"}],
  "hunters": ["grok", "agy"],
  "reviewers": ["agy", "grok"],
  "about": "Who asked for this audit, what the code is, what an attacker controls, where the specification is.",
  "counts": "What is a finding here, and what is not.",
  "proof": "How to build and run the code from $SRC inside $WORK, offline."
}
```

`auto` cuts files into slices by size. `slices` (`id`, `title`, `files` as `path:first-last`, `focus`) cuts by meaning and finds more in dense code. Both may be used. Optional: `setup` (shell, run once with `SRC`, `TOOLS` and `TARGET`, to prebuild what agents need), `known`, `proof_seconds`, and `harnesses`, which changes a built-in harness (`model`, `effort`, `slots`, `hours`) or adds one as `start` and `resume` argument lists.

`seeds/seeds.json` lists planted bugs as `{"id", "slice", "what", "diff"}`, each `diff` a `-p1` patch beside it. A seed counts as found when a finding cites its place, so read the matches.

## Running

`plan` prints the slices and the number of jobs. `run` carries on where it stopped, also after an exhausted quota; `--new` pins the current commit. Results are in `runs/<time>/REPORT.md`.

Agents get no tokens from the environment. Codex and Grok Build run in their own write sandbox; the `claude` and `agy` entries depend on those tools' permission modes and have not been tried here. Proofs run under `sandbox-exec` or `bwrap`, and are refused where neither exists.
