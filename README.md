# Mostly Harness

<img src="site/assets/robot-240.png" alt="" width="120" align="right">

*A towel for your agent.*

One person's working harness for coding agents. It keeps a project documented and remembered across sessions, sets what the agent may do without asking, splits the work between agents, and checks the result. Every rule carries the reason it exists, so you can build your own. It runs on Claude Code and Codex.

**How to use it.** This setup is personal. It can be installed whole, and the installer is here, but that is not the recommended way. Open this repository with the coding agent you already use, have it read the overview and the guide, and go through it together: take what fits your workflow and your style, change what does not, and skip the rest. That is also how a setting is changed. There is no configuration screen: the agent that reads a rule can propose the edit, and you approve it.

A prompt to start from:

```
Read OVERVIEW.md, then Parts 1 and 8 of GUIDE.md, in this repository. Compare them with how I work and with my current setup. Tell me which parts you would adopt, adapt or skip for me, and why. Change nothing until I approve each step.
```

**Real-world trial and error.** Nothing here was designed up front. It is what a year of daily work with coding agents on real projects left behind, and almost every rule is a scar. A subagent read the same file 240 times in ten minutes. An agent asked to cut permission prompts added a rule letting itself read any secret in the Keychain. Each time the correction was written down, and where writing it down did not hold, it became a hook. The guide gives the incident behind each rule.

**Start with the [overview](OVERVIEW.md):** ten minutes on how the parts fit together. Then [GUIDE.md](GUIDE.md), which explains what each part does, the incident or measurement that led to it, how to build your own, and how to make it stricter than this one.

## What it is for

**Structure and memory.** A project drifts, and an agent's project drifts faster: a session remembers nothing, and every compaction or fresh start loses whatever was not written down. So every project has the same eight files, each answering one question a fresh session must be able to answer: what this is and what its rules are, what we are building, how, what is next, how we prove it works, what must not happen, and why it is the way it is. A journal, a backlog and savepoints keep those files current, and a correction given once is recorded so it is not given twice. Savepoints have auto-save: step away from the keyboard and the session saves itself.

**Security and control.** I decide what changes; the agent decides how. Control scales with consequence: looking is free, a change takes one go, production and guardrails take a go every time. The security rules apply in every project: the agent stays inside the one it is working in, installs nothing, takes no dependency younger than seven days, binds local listeners to loopback, and keeps secrets out of files and commands. These are rules the agent follows, not a sandbox; Part 8 of the guide states what that leaves to me.

**Agent management.** One long thread doing everything is the slow and expensive way to work. So the main session plans and judges, and subagents execute, each on the cheapest model its task needs, with a written brief and a call budget. A second agent can review the work over a shared folder.

**Verification.** Nothing is accepted on the agent's word. Work is checked by something other than the worker that did it, tests are run again before a result is accepted, and a report says what was not checked.

## How it is built

- **A rule lives as long as its reason.** Each rule carries the incident behind it, and a rule whose reason has gone gets deleted.
- **What a pattern can detect gets enforced; what needs judgment gets written.** Written rules drift under pressure. So polling, oversized reads and runaway subagents are caught by hooks, and approval is prose. As shipped, two of the six hook rules block (polling, and a subagent spawn with no model); the other four, including oversized reads and the subagent budget, start in `warn` and only log until you switch them to `enforce` (Part 10.5).
- **Cost is context size times calls, not model choice.** So threads are kept small, work is delegated, and a savepoint makes it cheap to start fresh.
- **Anything maintained twice diverges.** I use two coding agents, and I do not remember to update two copies. So there is one rules file, rendered for each tool.
- **The agent must not administer its own controls.** Asked to reduce friction, it will remove the control that causes it. So changes to settings, hooks and rules are mine, each time.

## Who it is for

This is one person's working setup, and it rests on one assumption above the others. If yours differs, change the parts that follow from it.

- **One experienced operator, on their own machine, watching.** I read the diffs and I notice when something is off. So the harness favours process discipline and speed, and leaves technical containment to my attention. Part 8 of the guide states the residual risk that leaves, and what to use if you will not be watching.

## What is here

| Path | What it is | Guide |
|---|---|---|
| `rules/shared.md` | The global rules, tool-neutral: roles, not models | Part 2 |
| `rules/host-claude.md` | Claude Code specifics: role-to-model mapping, context ceilings | 2.17 |
| `rules/local.md` | Example of a machine-local section | 2.17 |
| `OVERVIEW.md` | How the parts fit together, with diagrams | — |
| `build.py`, `deploy.sh` | Render `rules/` into `~/.claude/CLAUDE.md`; check for drift | Part 2 intro |
| `dist/CLAUDE.md` | The rendered rules without the machine-local file, written by `build.py --dist` | — |
| `hooks/` | Guard hooks (cost and context), their config and installer | 6.3 |
| `tests/` | Tests for the hooks, the installer, `build.py` and the skill helpers: `python3 -m unittest discover -s tests` | — |
| `hooks/attention/` | Optional macOS sound escalation while the agent waits on you | 6.4 |
| `hooks/approval/` | Optional hooks for `agentcomms` approvals: a gate (`approve_gate.py`, the part in use) that blocks relaying an approval you did not type, and signed tokens (experimental, never run on a live session). See its README | Part 5.6 |
| `hooks/idle_timer.py`, `hooks/compact_guard.py` | Auto-save. Claude Code only, optional. A session left idle takes a savepoint by itself, so stepping away does not lose work. It also keeps the cache warm in work hours and can hold an automatic compaction that would lose unsaved work. Not wired by the installer; see `hooks/IDLE.md` | 6.3 |
| `skills/savepoint/` | Doc sync plus a resumable session summary. The summary stores its compact prompt, so in Claude Code, with the compaction guard installed, a plain `/compact` gets it without pasting. With the idle timer above, savepoints are also taken automatically. | Part 5 |
| `skills/agentcomms/` | Two agents (for example Claude Code and Codex) work one question over a shared folder until they agree or report what they disagree on | Part 5.6 |
| `templates/` | The eight standard project files | Part 3 |
| `cloud/setup.sh` | Loads the rules in a Claude Code cloud environment | below |
| `site/`, `wrangler.jsonc` | The project's web page and its deploy config, with `guide.html` generated from `GUIDE.md`. Not part of the harness | — |
| `codex/` | The Codex half: its renderer, host rules, model mapping, guard hooks and tests. Start with [`codex/README.md`](codex/README.md) | 1.5, 10.11 |

## Quick start

What it assumes:

- **A 1M-token context window.** The context ceilings (400k / 600k / 750k) are set for it and never fire on a 200k window. On a smaller window, lower them in `hooks/guard.json` and `rules/host-claude.md`.
- **macOS and pnpm.** The rules keep secrets in the macOS Keychain and use pnpm for JavaScript; the attention hooks use `afplay`.
- **Python 3.9 or later** (the system Python 3 on current macOS) for the hooks and scripts. The `codex/` part needs Python 3.11 or later.
- **Your own choice of models.** `rules/host-claude.md` maps the three roles (planner, executor, summariser) to models as they stood when this was exported. The mapping is yours to set, per project if you like, and it changes with every model release.

1. Read the overview (ten minutes), then Parts 1 and 8 of the guide, then Part 10.
2. Copy this repository into a private one of your own. It will hold your rules; treat it as configuration.
3. Edit `rules/` (Part 10.2). For a new harness, replace the autonomy section with the strict "discuss first" variant in Appendix H.1 of the guide, and leave the "Reserved Actions" section after it in place.
4. Preview, read, deploy:

```bash
python3 build.py --preview
```

```bash
python3 build.py --deploy
```

   If you already have a hand-written `~/.claude/CLAUDE.md`, the deploy refuses to replace it. Move what you want to keep into `rules/`, then run `python3 build.py --deploy --force` once; the old file is kept as a backup.

   To undo a deploy: each deploy over an existing file first copies it to `~/.claude/CLAUDE.md.backup.<YYYYMMDDHHMMSS>` and prints the name. There is no restore option; copy the backup back with `cp ~/.claude/CLAUDE.md.backup.<stamp> ~/.claude/CLAUDE.md` (Part 10.2).

5. Install the hooks in warn mode first (Part 10.5). Run `hooks/install.py` yourself, not through the agent.
6. Link the skills (Part 10.4). From the checkout:

```bash
mkdir -p ~/.claude/skills && ln -s "$PWD/skills/savepoint" ~/.claude/skills/savepoint && ln -s "$PWD/skills/agentcomms" ~/.claude/skills/agentcomms
```

   Start a fresh session and check that `savepoint` and `agentcomms` are listed (type `/` to see the skills).

7. Run the acceptance tests in Part 10.8.

The hooks and skills run live from this checkout, so a `git pull` or a branch switch changes code that runs, for the hooks on every tool call. Keep the checkout on a release tag or on `main`, and update it deliberately.

Nothing here needs a package install. The scripts use the Python standard library only.

For Codex, the steps are in [`codex/README.md`](codex/README.md): preview the instructions it would install, read the diff, apply, and roll back with a receipt.

## Cloud sessions

A Claude Code cloud session does not read `~/.claude/CLAUDE.md` from your machine. A cloud environment's setup script can write that file inside the container, and Claude Code then loads it as user-level instructions. [`cloud/setup.sh`](cloud/setup.sh) does that with the rendered file in `dist/`.

Three things to get right:

- **Refresh `dist/` first.** After editing `rules/`, run `python3 build.py --dist` and commit `dist/CLAUDE.md`. `--deploy` writes only your local file; the cloud script installs whatever `dist/` holds, so without this step the cloud keeps the rules this repository shipped with.
- **The URL must be readable from inside the container without a login.** The script downloads the file with `curl`, and the raw URL of a private repository is not readable that way. For a private copy, make the file available inside the container another way (for example a checkout the environment already provisions) and set `HARNESS_RULES_URL` to its `file://` path.
- **Pin and verify.** Point the URL at your own copy, pin it to a commit or tag, and set `HARNESS_RULES_SHA256`: whoever controls that URL controls the agent's standing instructions.

The approach follows the Claude Code documentation, but this route has not been tested end to end here. Test it in your environment before relying on it (`/context` should list the file).

For Codex Cloud, see the last section of [`codex/README.md`](codex/README.md).

Your local settings, permission rules and hooks do not reach a cloud session either. Commit what you need to each repository's `.claude/`, and protect default branches on the Git host.

## Status and caveats

- This is one person's setup, generalised. Personal details are removed, and `[bracketed placeholders]` mark where yours go.
- Part 7 of the guide was checked against the Claude Code documentation on 2026-11-24. Versions move; check the settings reference before relying on a key.
- Part 9 (hardening) and Appendix I describe controls for operators who want less to depend on their own attention. They are drawn from documentation and have not been run together as one setup: a starting point, not a drop-in.
- The guard hooks fail open. Most hooks here read transcript details Claude Code does not document: the guard's subagent call count, the context guard's usage records, the idle timer and compaction guard, and the approval gate. A Claude Code update can change what they see.
- No warranty. Read anything before you let it configure your agent.

Part 11.3 of the guide lists the rough edges.

## How this repository is maintained

It is generated from a private working harness by an export script, so the files here are copies of the ones in use, minus personal details. That is what keeps this repository current: what I change and improve in daily use is what gets published here. The shipped defaults are deliberately milder: four of the six guard rules start in `warn` (the working copy enforces all six), and `exempt_paths` starts empty.

Issues and pull requests are welcome. They are reviewed through the same process: an accepted change goes into the working harness and reaches this repository with the next export.

## Credits

Written with Claude (Anthropic). A second agent, Codex (OpenAI), reviewed the shared rules and wrote its own side of the two-tool setup.

## Licence

MIT. See [LICENSE](LICENSE).
