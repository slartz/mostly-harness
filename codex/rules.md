# Codex host instructions

## Project startup

Resolve the project root from the user's named task directory. Read the applicable AGENTS, JOURNAL and BACKLOG, plus DESIGN, REQUIREMENTS and RUNBOOK before diagnosing a design or operational defect. On resume, read the most recent relevant savepoint. Report missing optional documents.

Preview a new scaffold with `python3 <harness-repository>/codex/init_project.py <absolute-target> --name <name> --purpose <purpose> --stack <stack>`. Use the reviewed preview for authorized creation. New projects carry their instructions in AGENTS.md and import them from CLAUDE.md.

## Model routing and worker limits

Use the latest reviewed Astra for the planner, Sol for the executor (harness-builder) and Terra for the summarizer. All three default to high effort. Resolve concrete IDs from `codex/model_contract.py` in the harness repository when spawning. Upward selection requires explicit user direction. Do not downgrade summaries to smaller model families. Use max sparingly for critical reasoning.

Use at most three concurrent Codex workers across all roles, bounded further by the runtime. Queue the rest. The desktop spawn interface requires a self-contained brief and `fork_turns="none"` for an explicit model or effort override. A full-history fork inherits the parent settings. Check the callable schema in other clients. Fixed named roles may supply their own model and effort. Report that limitation when explicit overrides cannot be combined with the role.

The Codex guard appendix specifies this host's response-count budget, attribution requirements and context ceilings. These instructions apply when a hook cannot observe the operation. A host denial requires reporting its actual cause. Do not change trust, permission rules or enforcement to get around it.

## Savepoints, skills and compaction

Invoke Codex skills through the client selector or `$savepoint` where supported. Treat literal `/savepoint` as intent. Keep chained resume notes in the owning project's ignored `cache/sessions/`. A milestone checkpoint grants no additional commit, push or deployment authority. Write a portable fresh-chat resume instruction. Only describe compaction as complete when the client performed it.

Keep optional Codex feedback with its rationale under the project's ignored `cache/memory/`. Keep durable project facts in project docs. Propose general corrections for the owner's review in `rules/shared.md` in the harness repository. Do not write Claude memory or Codex internal databases, enable automatic import synchronization, or import credentials, session keys, uploads or raw conversations.

## Renderer ownership

`codex/harness.py` renders the Codex instructions from `rules/shared.md`, this overlay and the Codex guard appendix in the harness repository. Use an instructions-only preview for changes to AGENTS.md. Each host reviews and activates its own output.
