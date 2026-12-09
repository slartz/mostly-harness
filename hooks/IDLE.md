# Idle savepoint timer and compaction guard

Claude Code only. Not wired by `install.py`: the settings entries are below.

Claude Code summarises (compacts) a large conversation about 54 minutes after its last request,
with no savepoint. These hooks take a savepoint first, keep the prompt cache warm while the owner
is away during work hours, and can hold an automatic compaction that would lose unsaved work.

## Pieces

- `idle_timer.py` (`Stop`, run with `asyncRewake`): arms a timer after every turn. If no new
  main-chain user or assistant record reaches the transcript for `delay_minutes`, the context is
  at least `min_context`, and there is work with no recent savepoint, it wakes the session (exit 2)
  with `[idle-timer savepoint] ...`: the model runs the savepoint skill unattended, without
  compacting and without pushing, and ends its report with the skill's compact prompt for the
  owner to paste when he returns. Once the savepoint is recent, each later idle period wakes it
  with `[idle-timer tick k/m]` during work hours, up to `ticks` times. One automatic savepoint at
  a time per project: a session that finds another session's lock wakes with
  `[idle-timer deferred]` and retries after `retry_minutes`; after `max_deferrals` deferred wakes
  in a row it takes the lock over and wakes for its savepoint anyway. A session whose entrypoint is in
  `skip_entrypoints` is not armed (below, Headless sessions).
- Replies to the wakes: a tick or deferred wake gives the model one line to reply with, and no
  tools, so the owner comes back to a record of what happened:
  `Idle timer 14:30: kept warm (2 of 4), nothing changed.` or
  `Idle timer 14:30: another session is saving this project, retry in 10 min.` The last tick
  (`k` equals `ticks`, or the next wake would fall outside work hours) adds `, last` and a note on
  what comes next. When the context is at least the idle-compaction minimum, the note is
  `A summary should be waiting from about HH:MM if the computer stays awake: send any message to
  continue from it, no need for /compact.` (now plus `compact_after_minutes`); below it, `This session is under Nk, so it will
  not be compacted while idle.` The minimum is `CLAUDE_CODE_IDLE_COMPACT_MIN_TOKENS` if set and
  numeric, else `idle_compact_min` (default 300000). A savepoint wake that no tick will follow
  (`ticks` is 0, or the next wake would fall outside work hours) asks the model to put the same
  note just above the compact prompt.
- `idle_timer.py` (`UserPromptSubmit`): when the owner types a prompt, removes the quiet marker
  and releases this session's project lock. It also removes the waiting marker (below), unless
  the prompt starts with `/compact`.
- `compact_guard.py check` (`PreCompact`, matcher `auto`): decides whether to hold an automatic
  compaction (no recent savepoint, and the session is idle, or busy at a size where holding is
  safe). Mode `log` only records what it would do; mode `block` blocks it (exit 2) or, when it
  allows it, adds instructions for the summary (`post-savepoint <files>` or
  `no-savepoint compaction`). With a recent savepoint, the savepoint's instructions go on stdout
  in mode `log` too, so an automatic compaction gets the same prompt the owner would paste.
- Proof marker: every prompt the guard prints on stdout ends with
  `Also include the exact line "compact-guard <trigger> <YYYY-MM-DD HH:MM>" in the summary.`
  (`auto` or `manual`, local time). The line exists nowhere in the conversation, so finding it in a
  compaction summary proves Claude Code used the hook's stdout. To check, search the summary for
  `compact-guard auto` (or `compact-guard manual`). Where the guard printed nothing before, it
  still prints nothing. The total stays under Claude Code's 10,000-character cap for hook stdout.
- `compact_guard.py rewake` (`PreCompact`, `asyncRewake`): after a block, wakes the session to run
  the savepoint skill.
- Not a project (folder without `JOURNAL.md` and not mapped to a project): no savepoint is possible,
  so in mode `block` an automatic compaction is held all the same when the session is idle, or
  active inside the active range (never twice in a row). The owner's next typed prompt gets an
  `[idle-timer notice]` line: `/compact anyway` compacts it, or initialize the project.
- Manual `/compact` (`PreCompact`, matcher `manual`, `check` only): held once while an idle summary
  should be waiting (below). Otherwise, against an accidental `/compact` on unsaved work, it is held
  (exit 2, action `block`, reason `manual, no savepoint`) when the project has no recent savepoint
  (none, or work since it) unless the first word typed after `/compact` is an override word from
  `manual_override` (`anyway` or `force`, any case): `/compact anyway`. Text typed after
  `/compact` without that word does not get past it. The message names `/savepoint` and
  `/compact anyway`. In a folder that is not a project no savepoint is possible, so every manual
  `/compact` without the word is held, with a message to type `/compact anyway` or set the project
  up (`JOURNAL.md`) while the context is still there. The hold applies in mode `block`; mode `log`
  lets the compaction through and logs `would block (manual, no savepoint)`. A manual hold writes
  no `compact-held-<session>` marker and the rewake ignores it: the owner is at the keyboard. With
  the word and no recent savepoint, the reason is `manual, override`; in mode `block`, with nothing
  typed after the word, the hook adds the `no-savepoint compaction` instructions. An empty
  `manual_override` turns this rule off. In mode `log` or `block` (not `off`), if the project's
  savepoint is recent and nothing was typed after `/compact` (or only the override word), the hook supplies the savepoint's instructions (task state, open threads from
  its `open-threads:` line, the `post-savepoint` line, what to re-read on resume), so the owner
  has nothing to paste.
- Waiting summary: about 54 minutes after the last activity Claude Code writes a compaction
  summary in the background, and applies it when the next message arrives, if that is 60 minutes
  or more after the last activity. A `/compact` typed first throws the summary away and
  recompacts the whole conversation on a cold cache. So when `check` lets an automatic
  compaction through on an idle session (mode `log` or `block`), it writes the marker
  `compact-waiting-<session>` (time, last activity, transcript size, `warned`, and the recent
  savepoint's path if there is one). A held or
  non-idle automatic compaction removes it; mode `off` leaves it alone. The first manual
  `/compact` after that, with or without text typed after it, is held (exit 2, action `hold`,
  reason `manual, idle summary waiting`) if the session has been idle for `waiting_after_minutes`;
  the message says a summary should be waiting (the hook runs before Claude Code writes the
  summary, so it cannot confirm it), that any message continues from it, and that a second
  `/compact` compacts the full conversation. A first `/compact` that starts with an override word is
  not held. The second `/compact` goes through, with no override word needed; with nothing
  typed after it, it gets the instructions of the savepoint stored in the marker, if that file
  is still a savepoint (below), because the records the held `/compact` left in the transcript hide the savepoint
  from the usual check. The
  marker is dropped without a hold when the transcript has a new user or assistant record since
  it was written (the records `/compact` itself writes do not count). A manual compaction that
  goes through (a main-session `/compact` in mode `log` or `block` that is neither held nor blocked) removes it, since it
  recomputes the conversation; one typed while the session has been idle for less than
  `waiting_after_minutes` is not held. `hold_manual_once` false turns the hold off.
- `idle_lib.py`: shared code (config, log, transcript analysis, lock, markers).
- `attention/stop-sound.sh` and `attention/escalation.sh`: silent while the quiet marker
  `~/.claude/hooks/state/idle-quiet-<session>` exists (written before every wake, removed when the
  owner types).

The instructions are the compact prompt the savepoint stored in its summary file (`## Compact prompt`), used as written. A summary without that section gets a generic prompt built from its `chain:` and `open-threads:` lines.

A savepoint write is a main-chain `Write` of a `.md` file directly under `<project>/cache/sessions/`,
or a call of any other tool (`Bash`, `Edit`, ...) whose input names such a file, when that file was
modified from 2 seconds before to 600 seconds after the call. A read of an older savepoint (`cat`,
`grep`) fails the time test and does not count. If several files qualify in one call, the one
modified last counts; a record with no timestamp gets the `Write` rule only. The file must be a
regular file directly in the project's own `cache/sessions/` (real path of the project, then
`cache/sessions`): a symbolic link is not followed and is not a savepoint, wherever it points, and
the same test applies to the path saved in the waiting marker. The guard reads at most 256 KiB
(262144 bytes) of a savepoint; a larger file is not read at all, so its prompt is the generic one
naming only the file.

A savepoint is recent when the last savepoint write's file is still a savepoint (above), every turn
after its own is a tick or deferred wake, and its own turn ended at most `tail_minutes` after the
write. The hooks act only in a project folder (`CLAUDE_PROJECT_DIR`, else `cwd`) that contains
`JOURNAL.md`, and only in the main session.

**Folder map.** A session that runs in one folder but saves its work to another project (for
example a generated copy of a repository) is mapped with `project_map`: when the real path of the
session folder equals the real path of a key, the project is the mapped folder. The lock, the
savepoint detection (`<project>/cache/sessions/`) and the recency analysis then use the mapped
project, and a savepoint wake names it. The project, mapped or not, must contain `JOURNAL.md`.

## Headless sessions

A headless session (`entrypoint` `sdk-cli`, for example a scheduled run) records a hook wake as a
meta user record whose text starts with `Stop hook feedback:`. Such a record counts as a wake when it
starts with that prefix and carries an `[idle-timer ...]` tag; every other meta record is ignored.

By default the timer is not armed in a headless session at all: nobody returns to a scheduled run.
The entrypoint is the `entrypoint` field of the first transcript record that has one (first 200
lines), else `CLAUDE_CODE_ENTRYPOINT`. A skipped Stop logs `skip (entrypoint sdk-cli)`. The price: no
automatic savepoint after a scheduled run. An empty `skip_entrypoints` arms it there too. The guard
is unchanged.

## Sequence (defaults)

Owner leaves at 0:00. Savepoint wake at 0:45; ticks at 1:30, 2:15, 3:00 and 3:45 (inside work
hours); after the last tick the session idles until Claude Code compacts it, from a savepoint.

## Settings entries

`<harness>` stands for the checkout path. Replace it in every command with the absolute path,
written out (for example `/Users/you/mostly-harness`), and keep the single quotes around each file
path. The quotes are what makes a path with a space work: unquoted, such a path fails the file
test, the command exits 0 and the hook never runs. Inside the quotes `~` and `$HOME` are not
expanded, and a path that itself contains a single quote does not work in this form.

Each command starts with `[ -f '<file>' ] || exit 0`, so a moved or deleted checkout lets the hook
pass: a bare `python3 <missing file>` exits 2, which in these events would block every prompt and
every compaction, and wake the model with the error after every turn, until `settings.json` is
edited by hand.

```json
{
  "env": {"CLAUDE_CODE_IDLE_COMPACT_MIN_TOKENS": "300000"},
  "autoCompactWindow": 900000,
  "hooks": {
    "Stop": [{"hooks": [
      {"type": "command", "command": "[ -f '<harness>/hooks/idle_timer.py' ] || exit 0; exec python3 '<harness>/hooks/idle_timer.py'", "asyncRewake": true, "timeout": 3300}
    ]}],
    "UserPromptSubmit": [{"hooks": [
      {"type": "command", "command": "[ -f '<harness>/hooks/idle_timer.py' ] || exit 0; exec python3 '<harness>/hooks/idle_timer.py'", "timeout": 10}
    ]}],
    "PreCompact": [{"matcher": "auto", "hooks": [
      {"type": "command", "command": "[ -f '<harness>/hooks/compact_guard.py' ] || exit 0; exec python3 '<harness>/hooks/compact_guard.py' check", "timeout": 30},
      {"type": "command", "command": "[ -f '<harness>/hooks/compact_guard.py' ] || exit 0; exec python3 '<harness>/hooks/compact_guard.py' rewake", "asyncRewake": true, "timeout": 300}
    ]}, {"matcher": "manual", "hooks": [
      {"type": "command", "command": "[ -f '<harness>/hooks/compact_guard.py' ] || exit 0; exec python3 '<harness>/hooks/compact_guard.py' check", "timeout": 30}
    ]}]
  }
}
```

The `env` and `autoCompactWindow` lines are optional, are sized for a 1M-token context window, and
change Claude Code's own compaction in every session, not only these hooks: on a smaller window, or
if you do not want that, leave them out. `CLAUDE_CODE_IDLE_COMPACT_MIN_TOKENS` sets the context size
below which Claude Code does not compact an idle session (the timer also reads it for its note).
`autoCompactWindow` sets the context size, in tokens, at which Claude Code compacts a busy session
automatically; 900000 starts that before a 1M window is full, so the compaction is the proactive
kind the guard can hold. A per-model `autoCompactWindow` (under `modelSettings`) takes precedence
over the top-level key.

The Stop sound becomes `bash '<harness>/hooks/attention/stop-sound.sh'` (it replaces
`~/.claude/hooks/kill-escalation.sh; afplay /System/Library/Sounds/Purr.aiff &`).

## Configuration: `idle.json`

A missing or unreadable file turns both features off. `IDLE_CONF` overrides the path (tests).

| Key | Default | Meaning |
|-----|---------|---------|
| `project_map` | `{}` | session folder (absolute path) to project folder; ignored unless an object |

`idle_timer`:

| Key | Default | Meaning |
|-----|---------|---------|
| `enabled` | true | timer on or off |
| `delay_minutes` | 45 | idle time before a wake |
| `retry_minutes` | 10 | delay after a deferred wake |
| `ticks` | 4 | keep-warm wakes after a savepoint (keep at 6 or less) |
| `work_hours` | 07:00 to 01:00 | local time, start inclusive, end exclusive, may wrap midnight |
| `min_context` | 150000 | below this context, no wake |
| `max_savepoint_attempts` | 2 | savepoint wakes since the owner's last prompt before giving up |
| `max_deferrals` | 3 | deferred wakes in a row before taking the lock over |
| `lock_stale_minutes` | 30 | age at which a project lock is stale |
| `tail_minutes` | 15 | the savepoint's turn must end within this after the write |
| `settle_seconds` | 20 | wait before taking the transcript baseline |
| `poll_seconds` | 15 | how often the timer checks for activity |
| `compact_after_minutes` | 54 | when Claude Code writes the idle summary, after the last activity; for the note |
| `idle_compact_min` | 300000 | idle-compaction minimum for the note when `CLAUDE_CODE_IDLE_COMPACT_MIN_TOKENS` is not set |
| `skip_entrypoints` | `["sdk-cli"]` | entrypoints in which the timer is not armed |

`compact_guard`:

| Key | Default | Meaning |
|-----|---------|---------|
| `mode` | log | `off`, `log` (records what it would hold; still supplies a recent savepoint's prompt and holds the first manual `/compact` once while an idle summary should be waiting) or `block` |
| `idle_minutes` | 45 | quiet this long counts as an idle (not size-triggered) compaction |
| `active_block_min`, `active_block_max` | 600000, 940000 | context range in which an active session's compaction may be held, including one with a savepoint in progress |
| `rewake_seconds` | 60 | wait before the rewake |
| `not_twice_minutes` | 30 | an active session is never held twice within this, except one with a savepoint in progress (it holds the project lock), which is held inside the range each time |
| `hold_manual_once` | true | hold the first manual `/compact` while an idle summary should be waiting |
| `waiting_after_minutes` | 60 | idle time from which the summary counts as waiting |
| `manual_override` | `["anyway", "force"]` | first words after `/compact` that let a manual compaction through with no recent savepoint; empty turns the manual hold off |

## State and log

Under `~/.claude/hooks/state/`: `idle.log` (one line per decision: local time, session, script,
decision, reason, context), `idle-timer-<session>.token` and `.next`, `idle-quiet-<session>`,
`idle-lock-<hash of project path>`, `compact-decision-<session>.json`, `compact-blocked-<session>`,
`compact-waiting-<session>`.

## Limits

- Best effort: a sleeping Mac or a closed app delays or drops a wake.
- Claude Code caps consecutive stop-hook continuations at 8 unless a tool is called, so keep
  `ticks` at 6 or less.
- The guard cannot tell an idle compaction from a size-triggered one except by how long the
  transcript has been quiet (`idle_minutes`). Blocking a compaction that recovers from a
  context-limit error fails the request, so active sessions are held only inside the configured
  range, and never twice in a row. The exception is a session with a savepoint in progress (it
  holds the project lock): it counts as having unsaved work and is held inside the range each time
  until the savepoint ends.
- A wake is a normal model turn on the full context.
- Idle compaction is Claude Code's own, and it runs only while the computer stays awake after the
  last request. A session whose computer slept in that time (a closed lid) has not been seen to
  compact later. On return, `/compact` gets the savepoint's prompt.
- A summary written while idle is applied on the next message. An app restart before that message
  has been seen to lose it: the session comes back at full size.
- A tool call that modifies an older savepoint file counts as a savepoint write of that file.
- A project whose `cache` or `cache/sessions` folder is a symbolic link is not supported: its
  savepoints are not recognised, so the timer gives up after `max_savepoint_attempts`, and in mode
  `block` automatic compactions are held as for unsaved work.
- Seen live: Claude Code takes `PreCompact` stdout as instructions for an automatic compaction (an
  idle summary carried the `compact-guard auto` marker line). A held manual `/compact` is shown as
  `Compaction blocked by PreCompact hook: [command hook 1]:` followed by the hook's message, and
  `/compact anyway` then goes through.
- Not yet seen live: that a held `/compact` leaves the waiting summary in place, so the next
  message still continues from it.

Tests: `tests/test_idle.py`, `tests/test_attention.py`.
