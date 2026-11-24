---
name: savepoint
description: Sync changed project docs and write a resumable savepoint on savepoint, wrap-up, or checkpoint requests, or authorized milestone checkpoints. Preserve chained resume context. Do not use for a plain commit request.
---

# Savepoint for Codex

This is a Codex adapter to the shared workflow in this harness repository. **Never edit the original skill, Claude files, or Claude memory.**

Resolve this skill directory to its real path if it is a symlink. From there, the harness repository root is three directories up. From the repository root, verify the original with `shasum -a 256 -c codex/skills/savepoint/references/source.sha256` before loading it. If it differs, report source drift and review the changed workflow before using it; do not update the recorded hash automatically.

Read [the Codex adaptations](references/codex.md) first, then read the unchanged shared workflow at `skills/savepoint/SKILL.md` at the repository root. The adaptations explicitly replace the original host-specific steps; follow the remaining workflow. If the original source is unavailable, report that dependency and do not claim a complete savepoint.

Treat `$savepoint`, literal `/savepoint`, client skill selection and ordinary wrap-up/checkpoint wording as invocation intent. Guidance after the invocation still controls the topics, commit/push exclusions and compaction mode. Preserve all three original modes. A milestone-triggered checkpoint uses “without compacting” and the narrower authorization described in the adaptation.
