# Codex token-waste guards

These optional local hooks reinforce the guard appendix rendered into Codex's instructions. They process supported tool calls and fresh context measurements. The exported defaults have no path exemptions. Budget and reread start with attribution enforcement off.

| Rule | Default behavior and coverage |
|---|---|
| Background task output | Recognized file reads and shell references to `tasks/*.output` can be denied. Repeated native status or wait calls rely on the instructions. |
| Spawn model | Recognized spawn calls require an explicit model. The hook's literal exception is a `subagent_type` of `fork`. A host that supplies a fixed role model without an explicit argument may need the instruction fallback. |
| Large reads | Recognized structured readers and simple unbounded `cat` calls require a finite bound above 150,000 bytes. Images are exempt. |
| PDF reads | Recognized readers require pages. The instructions recommend at most 20 pages per call. The hook checks for a range argument, with no range-length validation. |
| Child response budget | At 150 recorded response updates, a verified child can use the allowlisted write, edit and report tools. Enforcement requires live caller attribution. |
| Rereads | Within 60 minutes, a verified caller's second unchanged unbounded read is denied. The same input can be retried within 120 seconds after denial if compaction lost the content. Enforcement requires live caller attribution. |
| Context nudges | At 300k fresh input tokens, the prompt nudge reports the size and recommends a savepoint and compaction, once per 100k band. At 500k, it asks the model to finish the current request and pause new work. These thresholds can exceed the runtime's context window. |

Unknown readers, arbitrary shell scripts and tools outside the local hook path depend on the instruction fallback. This is a productivity aid. Keep Codex's own security controls in place.

## Preview and apply

Run from the `codex/` directory in a trusted checkout on a POSIX system. The hooks use Python's standard library and file locking. The installer uses Python 3.11+ or an environment that already has the `tomli` compatibility module.

```sh
python3 hooks/install.py plan --out cache/guard-plan.json
```

Review the plan, including its exact `PreToolUse` and `UserPromptSubmit` commands. Apply the reviewed plan when ready.

```sh
python3 hooks/install.py apply --plan cache/guard-plan.json
```

The installer targets `~/.codex/config.toml`, or `.codex/config.toml` under the preview's explicit `--home`. Use a home outside the harness checkout and Claude's settings directories. The installer appends a marked block with both handlers after checking for source and target drift. Codex can load inline and JSON hooks from the same layer and may warn when both are present. [Codex hook discovery](https://learn.chatgpt.com/docs/hooks#where-codex-looks-for-hooks)

Preview or apply the instructions separately with [the main Codex harness](../README.md).

The installer backs up the original config with mode 0600 under `cache/waste-guards/backups/` and writes a receipt there. It refuses config with sensitive-looking fields or values, environment maps, or header maps before backup. These checks are heuristic. Review the config for sensitive data before approving a backup and keep the plan, backup and receipt local.

Open `/hooks` in a fresh local Codex CLI session to inspect, review and trust the exact new definitions. This step is separate from installing the TOML. Each generated command checks the four Python source hashes before running. Review changes to those scripts or paths by generating a new plan with `--upgrade-from cache/guard-plan.json` and a new output filename. The previous plan identifies the exact block eligible for replacement. [Codex hook configuration and trust](https://learn.chatgpt.com/docs/hooks#review-and-trust-hooks)

The commands read `guard.json` at runtime. `CODEX_WASTE_GUARD_CONFIG` selects an alternate policy for a process. Default state goes under `codex/cache/waste-guards/`, with hashed identities and minimal cursor metadata. The parser reads eligible local rollout records from `~/.codex/sessions` by default. Use the policy's `sessions_dir` for a different rollout directory.

## Disable and roll back

Use `/hooks` to disable the two definitions while reviewing a change or preparing to remove it. A receipt records the config hashes before and after apply and points to the mode-0600 backup. If the current config still matches the installed hash and the backup matches the before hash, restore the backup. A null before hash means apply created the config. In that case remove the created file only if it still matches the receipt.

Codex trust review and other configuration edits can change the installed hash. When it differs, preserve those changes and review a targeted reversal of the exact marked block using the reviewed plan. For an upgrade, the plan also records the prior block. Reopen Codex to confirm the intended hook state. [Codex hook review](https://learn.chatgpt.com/docs/hooks#review-and-trust-hooks)

## Verify coverage

```sh
python3 hooks/verify.py
python3 -m unittest discover -s tests -p 'test_*guard*.py'
python3 -m unittest discover -s tests -p 'test_attribution.py'
```

The pipe verifier and tests use synthetic rollouts, hook inputs and state. The tests exercise attribution isolation, guard denials, context nudges, plan drift refusal and backup behavior. Live tool interception, trust and rollout schemas depend on the local Codex version.

The attribution adapter correlates exact recorded call IDs or unique active turn IDs within eligible parent and immediate-child rollouts. Ambiguous or missing evidence leaves the caller unresolved. The budget counts distinct cumulative usage updates as a response proxy. Context uses the latest inclusive input count and treats usage preceding a compaction as stale.

Before enabling budget or reread, validate live parent and child attribution on the intended runtime. For a process-scoped pilot, set `attribution_probe` to true, leave `attribution_verified` false, and use a separate state directory. The probe emits hashed correlation metadata. Check distinct parent and child calls, sibling isolation, reread retry and the child-only budget. Keep the global gate off until live correlation and scoped enforcement pass, and repeat those checks after runtime or schema changes.
