# Codex adaptations to the shared savepoint workflow

Read this before the original skill. These instructions replace original steps 6, 7 and 8 and amend the other steps as below. They are host adaptations, not permission to change Claude.

## Savepoint modes

For “without compacting,” use the Codex soft ceiling of 300,000 input tokens, capped at 70% of the model’s context window when its size is reliably reported. At or above that ceiling, report the latest reliable input count, recommend the default or “and compact” mode, and honor the user’s choice. If the count is unavailable or predates compaction, follow the requested mode without estimating usage.

## Scope and continuity (steps 1–5)

Use the actual UTC clock. Work at the explicitly targeted project root. Keep the original JOURNAL prerequisite; when it is absent, explain the missing prerequisite and ask for a summary-only destination or initialization choice. Do not invent canonical documents. An explicit summary-only request can proceed within its scope.

For a Codex-only project the canonical documents are AGENTS, REQUIREMENTS, DESIGN, BACKLOG, TESTS, SECURITY and JOURNAL. CLAUDE.md is optional: do not flag its absence, create it, or count it as an incomplete Codex savepoint.

Capture Git status and existing file changes before doc updates. Update only already-existing, authorized, non-Claude documents whose meaning changed in the visible work window. **Never update CLAUDE.md, a .claude directory, the original skill or the original harness templates**, even though the source workflow lists them. Report relevant proposed Claude changes instead. Keep JOURNAL/BACKLOG in the main agent. Respect active file ownership; wait for a writer or skip and report that document.

Retain the original summary path, anchor, previous, chain and open-threads fields and all three modes. Do not use a summary from another project as an anchor. Select the newest relevant anchor by its timestamp and verify its project/path. If context does not establish that compaction occurred, preserve the chain rather than declaring it reset. Do not claim unavailable pre-compaction context was recovered. Use a unique suffix if a timestamp/slug path already exists; never overwrite a prior summary.

Keep summary body concise but sufficient to resume: current task, accepted constraints, decisions/rationale, touched files, pending work, verification results and uncertainties. Write no credentials, session keys, private identity details, uploads or raw transcript excerpts. This workflow creates a new distilled summary; it never imports old chat logs.

Use the original `cache/*` ignore convention where needed. Additionally ensure `cache/sessions/` and `cache/memory/` cannot be exposed by a later negation. Verify ignore behavior and whether summaries were already tracked. If tracked or still exposed, do not stage or untrack them silently: flag the condition and omit any commit that would include local continuity data. Do not delete cache content; it is valuable local data.

## Portable memory (replacement step 6)

Do not write `~/.claude/projects/.../memory/`, Codex internal memory databases, auth state or runtime session files. Put durable project facts into the existing DESIGN/JOURNAL/RUNBOOK as applicable. Optional local-only feedback or a memory index can live at `cache/memory/MEMORY.md`, with references to authoritative project docs instead of duplicating their content. Skip if no durable insight emerged.

A lesson appropriate to all projects is a proposed change to the Codex harness source, made only in a separately authorized harness task. A savepoint in an application project must not mutate global harness rules. Summarize any unpromoted lesson in the local savepoint so it is not lost.

## Commit and push (replacement step 7)

An explicit savepoint invocation preserves the source workflow's intended docs-only commit/push, unless the user says no commit/no push. An automatic milestone checkpoint grants no new commit/push authority; use existing explicit task authorization or report “local checkpoint only.” No mode grants production authorization.

Stage only this savepoint's authorized non-Claude doc changes and any ignore changes. Never run `git add -A`. If a changed document already contained user/other-agent work, do not stage the whole file: isolate only the savepoint hunks if unambiguous, otherwise leave the commit pending and explain the overlap. If unrelated changes are already staged, do not sweep them into a commit or unstage the user's work. Leave the savepoint uncommitted if it cannot be committed independently. Skip the commit when no eligible changes exist.

Before committing, inspect the staged diff, actual repository root and branch. Before each push inspect the effective push URL/refspec and deployment mapping, without printing credentials. Only push approved non-production targets. Do not infer safety from a branch named main; skip unknown or production targets pending specific authorization. Do not force-push, create new remote relationships or repair credentials. Report partial push failures separately. A failed commit is not a reason to push stale HEAD.

## Resume / compact prompt (replacement step 8)

“Without compacting” emits no compact prompt. Default emits a portable resume block last. “And compact” can recommend the client's compact control **only if it is actually available**; never claim the skill compacted the conversation. Do not assume this app accepts Claude's custom `/compact` arguments.

The block must preserve the original `post-savepoint <filename(s)>` marker and list all uncompacted chain files newest first, with absolute project paths. Tell a fresh session to read those summaries and applicable project docs, restating active task/constraints and next action. If a supported CLI accepts a custom compact instruction, the same block can be used there. Otherwise it is a fresh-thread reseed prompt; say which is being provided.

## Final report (step 9)

Report docs changed, summary path, missing/overlapping/ignored-file flags, memory outcome, validation and exact commit/push status. “Local only,” “commit pending,” and “one remote failed” are distinct states. Never claim discovery, import, compaction, commit, push or global memory update without evidence. Print the resume/compact block last when the mode calls for one.
