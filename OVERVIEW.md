# Mostly Harness — An Overview

*How the parts fit together, in ten minutes. The [README](README.md) says what the harness is for and how to install it. The [guide](GUIDE.md) gives every rule and the reason for it. This page is the map between the two.*

## Where it sits

Claude Code and Codex are the agents: they run the model, call the tools and edit the files. Mostly Harness is not another agent. It is what goes around one: the standing rules it reads, the documents that carry a project from one session to the next, the procedures it runs by name, and a few hooks that stop the habits that cost the most.

![Where the harness sits: the operator above, the six parts of the harness in the middle, Claude Code and Codex below, and containment underneath, not provided by the harness](site/assets/overview/architecture.svg)

Two things follow from that position.

- **It gets better when the tools do.** Nothing here replaces the agent's own loop, so a new model or a new release of either tool is used as it arrives.
- **It does not contain the agent.** What the agent is technically able to do is set by the tool's permissions, the operating system's sandbox and the network. The harness shapes what the agent does inside those limits. It does not draw them.

## The six parts

### Shared rules

One file of rules, written for roles and not for models, and rendered for each tool so the two copies cannot drift apart. The rules say what needs approval, what stays inside the project, how work is delegated and how it is checked.

### Project documents

A session starts with no memory. So every project keeps the same eight files, one for each question a fresh session has to be able to answer before it can work safely.

![Eight files, one question each](site/assets/overview/eight-files.svg)

The split between `DESIGN.md` and `JOURNAL.md` matters most. The design says how the project is built; the journal says why. Without the why, an agent reads a deliberate decision as a mistake and repairs it.

### Savepoints, and auto-save

Every call re-reads the whole session, so a long session gets slower and more expensive as it grows. A savepoint writes the session's state where the next one can find it: the project documents are brought up to date, a summary is written that a fresh session can resume from, the corrections given along the way are saved, and the documents are committed (and pushed, where the remote is private and not production). After that the session can be compacted or closed and nothing is lost.

![Context carried per call, with one long session and with savepoints](site/assets/overview/savepoint.svg)

A savepoint does not have to be asked for. With the optional idle timer in Claude Code, a session that is left alone saves itself: **auto-save**. Step away from the keyboard and the work is saved, before the tool compacts the idle session on its own and before anything else can happen to it. There is nothing to remember and nothing to tidy up afterwards. An automatic savepoint commits and does not push.

A savepoint is a checkpoint of what is known, not of the machine. It does not restore running processes, uncommitted code or the state of outside services.

### Roles and delegation

One thread doing everything is the slow and expensive way to work. The main session plans and judges. Execution goes to subagents, each on the cheapest model its task needs, each with a written brief and a budget of calls. The rules name roles (planner, executor, summariser) and not models: which model fills which role is decided per project, and changes with every model release.

### Guard hooks

Small scripts that the tool runs before a tool call. They catch the habits that written rules failed to stop: polling a background task, reading a large file whole, re-reading a file that has not changed, a subagent that never hands back.

### Agentcomms

A second agent, usually the other vendor's, works the same question over a shared folder until the two agree on one result or report what they disagree on.

![Two agents, one question: the exchange runs through a shared folder, and approvals come only from the owner](site/assets/overview/agentcomms.svg)

The other agent's messages are opinions. Approval comes only from the owner. The exchange is for work that takes several rounds, where each side holds context the other lacks; a single second opinion on a diff needs less than this.

## Who decides what

The owner decides what changes; the agent decides how. How often the agent has to ask depends on what the action could cost.

![Control scales with consequence: looking is free, a change takes one go, anything that cannot be taken back takes a go every time](site/assets/overview/control-tiers.svg)

## What is written and what is enforced

A rule can hold at four strengths.

![How strongly a rule holds: instruction, detection, enforcement, containment, and what sits on each rung as shipped](site/assets/overview/enforcement-ladder.svg)

Most of this harness sits on the first rung, and that includes the security rules. That is deliberate for the setup it was built for: one experienced operator, on their own machine, reading the diffs. It is also the first thing to change for anyone who will not be watching. As shipped:

| Rule | Claude Code | Codex |
|---|---|---|
| Do not poll a background task's output | Blocked | Logged |
| Name a model on every subagent | Blocked | Logged |
| Bound the read of a large file | Logged | Logged |
| Read PDFs by page range | Logged | Logged |
| Subagent call budget | Logged | Off |
| Do not re-read an unchanged file | Logged | Off |
| Context ceilings | A reminder in the prompt | A reminder in the prompt |
| Relay only an approval the owner typed | Blocked, with the optional gate | Not available |
| What needs approval | Written rule | Written rule |
| Stay inside the project | Written rule | Written rule |
| Install nothing | Written rule | Written rule |
| No dependency younger than seven days | Written rule | Written rule |
| Local listeners on loopback only | Written rule | Written rule |
| Secrets out of files and commands | Written rule | Written rule |
| The agent does not change its own settings, hooks or rules | Written rule | Written rule |

"Logged" means the hook records what it would have blocked; one line in `guard.json` turns a rule from logging to blocking. Part 8 of the guide states the risk this leaves and who carries it. Part 9 shows how to move rules up the ladder, starting with the one that matters most: making the settings and hooks something the agent cannot edit.

## How a rule is made

None of the rules was designed up front. Each is what was left after something went wrong.

![How a rule is made: an incident, a correction saved to memory, a rule, a hook, and a way out when the reason has gone](site/assets/overview/failure-loop.svg)

A correction starts in memory. If it keeps applying, it is promoted to the shared rules, where both tools read it. If it keeps being broken and a pattern can detect the violation, it becomes a hook. A rule whose reason has gone is deleted. The guide keeps the incident behind each rule, so a reader can judge whether the reason applies to them.

Birgitta Böckeler's [article on harness engineering](https://martinfowler.com/articles/harness-engineering.html) calls this the steering loop: when a problem recurs, the human improves the controls around the agent instead of correcting the agent once more.

## What it is not

- **Not a sandbox.** It makes a dangerous action less likely. It does not make it impossible.
- **Not an agent, and not a workflow engine.** It does not take an issue and return a pull request an hour later. It is for an engineer who stays in the work and wants to stay in control of it.
- **Not something to install and forget.** It is one person's working setup. The intended use is to read it with the coding agent you already have, keep the rules that fit how you work and change the rest. The [README](README.md) says how.

## Where to go next

| To… | Read |
|---|---|
| Install it | The quick start in the [README](README.md) |
| Understand the idea in more depth | Parts 1 and 8 of the [guide](GUIDE.md) |
| See every rule and why it exists | Parts 2 to 7 |
| Make it stricter | Part 9 |
