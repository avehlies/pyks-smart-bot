# CLAUDE.md

## Subagents and models

Delegate work to subagents, and pick each one's model by the kind of work:

| Work | Who does it | Model |
|---|---|---|
| Orchestrating: planning, splitting up tasks, reviewing subagent results, talking to the user | the main session | `opus` |
| Research: reading the codebase, tracing behavior, answering "how does X work" | subagent | `opus` |
| Implementation: writing and editing code and tests | subagent | `sonnet` |
| Running tests, linting, formatting, and GitHub commands (`git push`, `gh pr ...`, CI checks) | subagent | `haiku` |

- Handle small tasks directly instead of delegating them, such as a one-file edit, a quick lookup or a single command. Each subagent starts cold and re-reads what it needs, so for small work delegating costs more tokens than it saves.
- Always pass `model` explicitly when spawning a subagent.
- Give each subagent a self-contained prompt with the file paths, the goal and what to report back, since it starts without this conversation's context.
- The orchestrator checks subagent results before telling the user something is done.
