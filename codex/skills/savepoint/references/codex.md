# Codex adaptations to the shared savepoint workflow

Read this before the original skill. These instructions replace original steps 6, 7 and 8 and amend the other steps as below. They are host adaptations, not permission to change Claude.

## Savepoint modes

For “without compacting,” use the Codex soft ceiling of 300,000 input tokens, capped at 70% of the model’s context window when its size is reliably reported. At or above that ceiling, report the latest reliable input count, recommend the default or “and compact” mode, and honor the user’s choice. If the count is unavailable or predates compaction, follow the requested mode without estimating usage.

## Scope and continuity (steps 1–5)

Run the verified `savepoint_prep.py` beside the shared workflow as directed in step 1, passing the absolute project root and kebab-case slug. Use its UTC timestamp, summary filename and project facts. Before running it, verify any existing `cache/`, `cache/sessions/` and candidate summary files resolve inside the targeted project. The helper reads the newest summary in full. If it exceeds the read-size limit, or if the helper cannot run safely or fails, use the step 1 `date -u` and manual checks with a bounded frontmatter read. Verify the project and path of any summary used as an anchor from the summary itself because the helper does not return its `project` field.

Keep the original JOURNAL prerequisite. When it is absent, explain the missing prerequisite and ask for a summary-only destination or initialization choice. Do not invent canonical documents. An explicit summary-only request can proceed within its scope.

For a Codex-only project the canonical documents are AGENTS, REQUIREMENTS, DESIGN, BACKLOG, TESTS, SECURITY and JOURNAL. CLAUDE.md is optional: do not flag its absence, create it, or count it as an incomplete Codex savepoint.

Capture complete Git status and existing file changes before doc updates because the helper reports at most 20 status entries. Update only already-existing, authorized, non-Claude documents whose meaning changed in the visible work window. **Never update CLAUDE.md, a .claude directory, the original skill or the original harness templates**, even though the source workflow lists them. Report relevant proposed Claude changes instead. Keep JOURNAL/BACKLOG in the main agent. Respect active file ownership; wait for a writer or skip and report that document.

Retain the original summary path, anchor, previous, chain and open-threads fields and all three modes. Select the newest relevant anchor by its timestamp and verify it belongs to this project. If context does not establish that compaction occurred, preserve the chain rather than declaring it reset. Do not claim unavailable pre-compaction context was recovered. Resolve the summary destination within the project before writing, and use a unique suffix if the timestamp/slug path already exists.

Keep summary body concise but sufficient to resume: current task, accepted constraints, decisions/rationale, touched files, pending work, verification results and uncertainties. Write no credentials, session keys, private identity details, uploads or raw transcript excerpts. This workflow creates a new distilled summary; it never imports old chat logs.

Use the original `cache/*` ignore convention where needed. Additionally ensure `cache/sessions/` and `cache/memory/` cannot be exposed by a later negation. Verify ignore behavior and whether summaries were already tracked. If tracked or still exposed, do not stage or untrack them silently: flag the condition and omit any commit that would include local continuity data. Do not delete cache content; it is valuable local data.

## Portable memory (replacement step 6)

Do not write `~/.claude/projects/.../memory/`, Codex internal memory databases, auth state or runtime session files. Put durable project facts into the existing DESIGN/JOURNAL/RUNBOOK as applicable. Optional local-only feedback or a memory index can live at `cache/memory/MEMORY.md`, with references to authoritative project docs instead of duplicating their content. Skip if no durable insight emerged.

A lesson appropriate to all projects is a proposed change to the Codex harness source, made only in a separately authorized harness task. A savepoint in an application project must not mutate global harness rules. Summarize any unpromoted lesson in the local savepoint so it is not lost.

## Commit and push (replacement step 7)

An explicit savepoint invocation preserves the source workflow's intended docs-only commit/push, unless the user says no commit/no push. An automatic milestone checkpoint grants no new commit/push authority; use existing explicit task authorization or report “local checkpoint only.” No mode grants production authorization.

Stage only this savepoint's authorized non-Claude doc changes and any ignore changes. Never run `git add -A`. If a changed document already contained user/other-agent work, do not stage the whole file: isolate only the savepoint hunks if unambiguous, otherwise leave the commit pending and explain the overlap. If unrelated changes are already staged, do not sweep them into a commit or unstage the user's work. Leave the savepoint uncommitted if it cannot be committed independently. Skip the commit when no eligible changes exist.

Before committing, inspect the staged diff, actual repository root and branch. If the Git top level differs from the targeted project root, report it and skip this step. Before each push inspect the effective push URL/refspec and deployment mapping, without printing credentials. Only push approved non-production targets. Do not infer safety from a branch named main; skip unknown or production targets pending specific authorization. Do not force-push, create new remote relationships or repair credentials. Report partial push failures separately. A failed commit is not a reason to push stale HEAD.

## Resume / compact prompt (replacement step 8)

“Without compacting” emits no compact prompt. Default emits a portable resume block last. “And compact” can recommend the client's compact control **only if it is actually available**; never claim the skill compacted the conversation. Do not assume this app accepts Claude's custom `/compact` arguments.

The block must preserve the original `post-savepoint <filename(s)>` marker and list all uncompacted chain files newest first, with absolute project paths. Tell a fresh session to read those summaries and applicable project docs, restating active task/constraints and next action. If a supported CLI accepts a custom compact instruction, the same block can be used there. Otherwise it is a fresh-thread reseed prompt; say which is being provided.

## Final report (step 9)

Use the fixed structure in shared step 9, including the summary's open threads and next steps verbatim. Include validation and any missing, overlapping or exposed local files under **Flags**. In **Commit and push**, distinguish a local-only checkpoint, a pending commit and a partial push. Never claim discovery, import, compaction, commit, push or global memory update without evidence.

Use the review heading `## Review before resuming` for a fresh-chat prompt or “without compacting.” For a fresh-chat prompt, tell the user to paste it into a new chat. When the mode calls for a supported compact prompt, keep the shared review heading and name the available compact control. Print the resume or compact block last. For “without compacting,” omit both the block and the instruction to paste it.
