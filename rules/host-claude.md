## Claude Code Specifics

### Roles → Models

| Role | Model | Default effort | Up |
|------|-------|----------------|-----|
| Planner | **Fable** | high | xhigh for hard planning or debugging; max sparingly |
| Executor | **Opus** | high | xhigh for hard tasks; max sparingly |
| Summarizer | **Sonnet** | high | when needed |

- **The main session runs on Fable by default.** Never below high effort on any model.
- **When an Opus session is the master,** upward is gated: it may spawn Fable without asking for a judgment deliverable, capped at 2 such spawns per session; beyond that, or anything execution-shaped, say it's needed and ask. Only the master spawns Fable — subagents never do.
- Rationale: capability ceiling matters for insight-limited work (planning, hard design); harness diligence matters for execution — Opus outperforms Fable on long-horizon agentic execution, so routing execution to Opus is correctness, not economy.
- **Max is not a better xhigh** — it's variance reduction for one critical shot and can actively overthink. Use sparingly.
- Defaults assume a normal week; the user may declare a tight/loose week to shift everything a notch.
- **Effort per spawn:** the Agent tool takes `effort` as well as `model`. Leave it unset for routine work — the subagent then runs at the session's level (high by default). Set `xhigh` on a spawn for hard planning, debugging or review; `max` only on the user's word. Never set a spawn below high.

### Mechanics

- **Fleets/workflows (ultracode):** propose, never self-launch.
- **Bounded reads:** `limit`/`offset` on anything over ~150 KB, `pages` on PDFs, grep/sed through Bash for large files.
- **Waiting:** background work notifies on completion, so wait for the notification; to wait on a condition use `Monitor` with an until-loop, or `ScheduleWakeup`. Reading a task's `.output` file is blocked by the guard hook.
- **Context ceilings in the main thread: 400k soft, 600k hard, 750k critical.** At 400k the guard hook posts an FYI once per 100k: mention the number, keep working. At 600k: finish the current request, then stop and do not start new work unless the user explicitly says to continue. At 750k: pause once — don't act on that request, ask whether to compact now, finish the current piece, or continue to a named check-in point, then follow the answer. The savepoint is `/savepoint`. Compaction that only happens when the harness forces it (near 1M) is the single largest cost pattern observed.
