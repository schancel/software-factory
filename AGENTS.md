# software-factory

This repository *is* the skills. There is no application to build.

- Skills live in `.agents/skills/`. Shared facts live in `.agents/references/`. Tracker verbs live in `.agents/bindings/`. Which tracker is `.agents/binding`. Per-harness lane-resolution mechanics live in `.agents/harnesses/` — never the vendor model choice itself.
- One home per fact. If a rule appears in two skills, move it to `references/` and point both at it.
- One control is enough. If two steps guard the same failure, remove one.
- Product-specific lore (language build mutexes, serialized browser suites, a `private/` tree, lane-to-model maps) does not belong here. It belongs in the consuming repo's `AGENTS.md`.
- Scripts in `.agents/scripts/` report. They do not claim, merge, or close. `test-skill-docs` checks that the kernel's files exist, not what they say.
- Documentation is checked for form (links, frontmatter), never for wording. A test that pins prose is a second copy of the prose.
- `$review` is the only skill that lands. `$backlog-grooming` does not dispatch. `$coordinate` does not pick the next backlog item.
- Do not reintroduce an all-in-one `backlog` skill. Intake, grooming, dispatch, implement, coordinate, review, and audit stay separate.

When editing a skill, load it and the references it points to, and apply the same proportionality rule the skills teach: if a sentence does not change agent behavior, delete it.
