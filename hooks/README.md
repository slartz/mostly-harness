# Guard hooks

Harness-level enforcement of the token-waste rules from the 2026-09-13 usage
analysis. Hooks are global, so they
apply to the main session and to every subagent, in the desktop app, the CLI,
and the SDK-driven scheduled tasks alike.

| File | Event | Purpose |
|---|---|---|
| `guard.py` | PreToolUse (all tools) | Blocks or logs the six waste patterns below |
| `context_guard.py` | UserPromptSubmit | Three-tier context nudge: soft at `context_soft` (FYI), hard at `context_hard` (finish, then stop), critical at `context_critical` (pause and ask once) |
| `guard.json` | — | Modes and thresholds; edit and it takes effect on the next call |
| `install.py` | — | Wires both into `~/.claude/settings.json` (`--remove` undoes it) |
| `approval/` | PreToolUse (Bash), UserPromptSubmit | Optional hooks for `agentcomms` approvals; not wired by `install.py`, see `approval/README.md` |

Log of every decision: `~/.claude/hooks/state/guard.log`
(`ENFORCE` = blocked, `WARN` = would have blocked, `NUDGE` = context line injected,
`DEBUG` = subagent flag, agent id, hook event and tool name, only while `"debug": true`).
`install.py` creates the state directory with the default mode (0755 under the usual umask 022).
Where the directory or the log is missing, `guard.py` creates the directory 0700 and the log 0600,
and `context_guard.py` creates both with the default modes (0755 and 0644 under umask 022); an
existing directory or log keeps its mode. After a normal install the directory is 0755, and the
log's mode depends on which of the two guards writes first.

## Rules

| Rule | Trigger | What the model is told |
|---|---|---|
| `taskoutput` | Read or Bash on a background task's `tasks/*.output` | Don't poll; wait for the notification or use Monitor |
| `agentmodel` | Agent spawn with no `model` (fork exempt; an agent type whose own definition in `~/.claude/agents` or `.claude/agents` sets `model:` passes; plugin agents are not looked up) | Set the model explicitly: the cheapest model the task's logic needs |
| `readsize` | Read of a file > `read_max_bytes` with no `limit` or `pages` (images exempt) | Use offset/limit, or grep/sed through the shell |
| `pdf` | Read of a `.pdf` with no `pages` | Read ≤ 20 pages per call or extract text |
| `budget` | Subagent past `budget_calls` API calls | Only Write/Edit/SendMessage/SubagentHandback remain; write the deliverable and hand back |
| `reread` | Unbounded Read (no `limit`, `offset` or `pages`) of a file already read, unchanged, within `reread_window_min` | It's in context; an identical re-issue within `reread_grace_sec` passes (post-compaction escape) |
| context (soft) | Last call's context ≥ `context_soft` (400k), once per 100k band crossed | FYI only: one line, worth considering a compact when the cycle completes; keep working |
| context (hard) | Last call's context ≥ `context_hard` (600k), every prompt | Finish the current request, then stop; no new work unless the user explicitly says to continue |
| context (critical) | Last call's context ≥ `context_critical` (750k), once at crossing, then FYI per 50k | Pause: don't act on that request, ask the user (compact now / finish this piece / new check-in point) and follow their answer for the rest of the thread. All tiers are silent right after a `compact_boundary` (the last usage record is stale) |

Each rule's mode is `enforce`, `warn`, or `off`. All six are enforced since
the working harness adopted them (the owner's call); this public copy starts four of them
in `warn`. `exempt_paths` (default: none) skips all three Read guards (`readsize`, `pdf`
and `reread`) for paths where a scheduled job legitimately reads large PDFs whole.

**How a subagent is identified.** Inside a subagent the hook still receives the
*parent's* `transcript_path` and `session_id`. Current Claude Code adds
`agent_id` and `agent_type` to the hook input, and the subagent's transcript is
`<session>/subagents/agent-<agent_id>.jsonl` — `guard.py` uses that directly
(since 2026-11-24). On builds that send no `agent_id` it falls back to the old
lookup: the call's `tool_use_id` in the tail of `<session>/subagents/*.jsonl`
(newest first), retried for up to ~300 ms because the transcript append is
asynchronous. That lookup alone was no longer reliable: on 2026-11-24 it
attributed three of three calls of a short subagent to main. The `budget` rule
and the per-agent `reread` state depend on this.

`install.py` writes each hook command as `[ -f PATH ] || exit 0; exec python3 PATH`
(PATH shell-quoted), so a moved or deleted checkout allows tool calls instead of
blocking them all. An entry is its own only if the command runs this checkout's
`guard.py` or `context_guard.py` (the same resolved path, in that form or an older bare
`python3 PATH`, quoted or not); install replaces those and remove deletes them, and every
other entry is left exactly as it was. Hooks from another tool or another path that use
the same script names stay in place, and their count is printed. After moving the
checkout, entries pointing at the old location are not removed by the installer and must
be deleted by hand. It prints every entry it replaces or removes, creates `settings.json` if it is
missing, and writes it atomically. A backup is never overwritten: a second run in the
same second gets a `.1` suffix. A symlinked `settings.json` is written through, so the
link stays a link.

`install.py` must be run by the owner: the auto-mode classifier blocks Claude from
editing `~/.claude/settings.json` or writing under `~/.claude/hooks`.

The installed entries run the scripts live from this checkout, so a `git pull` or a branch
switch changes code that runs on every tool call. Keep the checkout on a release tag or on
`main`, and update it deliberately.

## Why these six

From 45 days of transcripts: two-thirds of spend was cache reads of 200k–1M
contexts; 90% of repeated tool calls were inside subagents, the worst a
subagent Reading a task output file 240 times in ten minutes; every one of the
631 oversized Reads was unbounded; 18% of Read volume was re-reads of
unchanged files; the median subagent made 23 calls but the top ten made
242–613 at 400k–684k context, returning as little as 392 characters.

## Idle timer and compaction guard (Claude Code only)

Separate from the guard above, and not wired by `install.py`: the settings entries are in
`IDLE.md`, with the full description, every setting and the limits.

| File | Event | Purpose |
|---|---|---|
| `idle_timer.py` | Stop (`asyncRewake`), UserPromptSubmit | Savepoint wake after an idle delay, then keep-warm ticks in work hours |
| `compact_guard.py` | PreCompact (`auto`, `manual`) | `check` holds or annotates a compaction (mode `off`, `log` or `block`); `rewake` wakes the session to save after a hold |
| `idle_lib.py` | — | Shared code: config, log, transcript analysis, lock, markers |
| `idle.json` | — | Settings for both; a missing or unreadable file turns both off |

Log of every decision: `~/.claude/hooks/state/idle.log`. Start the guard in `log` and move it
to `block` after reading the log for a few days.
