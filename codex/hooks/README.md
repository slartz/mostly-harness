# Codex token-waste guards

These optional local hooks reinforce the guard appendix rendered into Codex's instructions. The four independent tool checks start in warning mode and log recognized violations. The budget and reread checks start off, with attribution enforcement disabled. The shipped policy has no path exemptions.

| Rule | Default behavior and coverage |
|---|---|
| Background task output | Recognized file reads and shell references to `tasks/*.output` can be denied. Repeated native status or wait calls rely on the instructions. |
| Spawn model | Recognized spawn calls require an explicit model. The hook's literal exception is a `subagent_type` of `fork`. A host that supplies a fixed role model without an explicit argument may need the instruction fallback. |
| Large reads | Recognized structured readers and simple unbounded `cat` calls require a finite bound above 150,000 bytes. Images are exempt. |
| PDF reads | Recognized readers require pages. The instructions recommend at most 20 pages per call. The hook checks for a range argument, with no range-length validation. |
| Child response budget | At 150 recorded response updates, a verified child can use the allowlisted write, edit and report tools. Enforcement requires live caller attribution. |
| Rereads | Within 60 minutes, a verified caller's second unchanged unbounded read is denied. The same input can be retried within 120 seconds after denial if compaction lost the content. Enforcement requires live caller attribution. |
| Context nudges | The soft ceiling is 300k input tokens and the hard ceiling is 500k. Both use the latest input count, which already includes cached tokens. A reliable reported context window caps them at 70% and 90% of that window, respectively. At the soft ceiling the hook recommends a savepoint and compaction, once per additional 100k tokens. At the hard ceiling it asks the model to finish the current request and pause new work. |

Unknown readers, arbitrary shell scripts and tools outside the local hook path depend on the instruction fallback. This is a productivity aid. Keep Codex's own security controls in place.

## Preview and apply

Run from the `codex/` directory in a trusted checkout on a POSIX system. The hooks use Python's standard library and file locking. The installer uses Python 3.11+ or an environment that already has the `tomli` compatibility module.

```sh
python3 hooks/install.py plan --out cache/guard-plan.json
```

Review the plan, including its exact `PreToolUse` and `UserPromptSubmit` commands. Plan output files go in the checkout's ignored `codex/cache/` directory. New definitions use `/usr/bin/python3` by default. If needed, pass `--python` with the absolute path to a trusted, persistent Python 3.9+ interpreter. Apply the reviewed plan when ready.

```sh
python3 hooks/install.py apply --plan cache/guard-plan.json
```

The hook installer assumes the default Codex layout and ignores `CODEX_HOME`. It targets `~/.codex/config.toml` by default. With `--home DIR` it targets `DIR/.codex/config.toml`, so pass the parent of `.codex`. If your client uses a custom location, check that the preview targets the config it actually loads. Use a home outside the harness checkout and Claude's settings directories. The installer appends a marked block with both handlers after checking for source and target drift. Codex can load inline and JSON hooks from the same layer and may warn when both are present. [Codex hook discovery](https://learn.chatgpt.com/docs/hooks#where-codex-looks-for-hooks)

Preview or apply the instructions separately with [the main Codex harness](../README.md).

The installer backs up the original config with mode 0600 under `cache/waste-guards/backups/` and writes a receipt there. It screens parsed keys and values, recognizable credential strings, environment maps, and header maps before backup. Review the config for sensitive data before approving this heuristic screen and keep the plan, backup and receipt local.

Open `/hooks` in a fresh local Codex CLI session to inspect, review and trust the exact new definitions. Each generated command checks four Python source hashes and executes the verified bytes. Changed or missing sources, or an unavailable hook interpreter, produce a warning and exit successfully. The instruction fallback still applies during review. Generate a new plan with `--upgrade-from cache/guard-plan.json` and a fresh output filename to review new scripts or paths. The previous plan identifies the exact block eligible for replacement. [Codex hook configuration and trust](https://learn.chatgpt.com/docs/hooks#review-and-trust-hooks)

The installer records the digest of `guard.json` for preview and apply. The commands load the current policy at runtime, outside the Python source hash checks. Review policy edits and any file selected through `CODEX_WASTE_GUARD_CONFIG` before using them. Default state goes under `codex/cache/waste-guards/runtime-v2/`, with hashed identities and minimal cursor metadata. Use a separate state directory when switching runtime versions if you override the default. The parser reads eligible local rollout records from `~/.codex/sessions` by default. Use the policy's `sessions_dir` for a different rollout directory.

Older installations keep the hash-mismatch behavior embedded in their original trusted commands. If the first pull of this release blocks a Codex session, use an ordinary terminal to preview the upgrade with the prior plan, review it, and apply it, or uninstall the prior plan as described below.

## Disable and roll back

Use `/hooks` to disable the two definitions. From `codex/`, uninstall with the plan that installed the current block and its matching hook receipt. Replace `TIMESTAMP` below with the timestamp in the `backup` path printed by `hooks/install.py apply`.

```sh
python3 hooks/install.py uninstall --plan cache/guard-plan.json \
  --receipt cache/waste-guards/backups/TIMESTAMP/receipt.json
```

If you applied the main harness before adding the hooks, **uninstall the hooks with their receipt first, then roll back the main harness with its own receipt**. For the main guide's example plan, run the following from the repository root:

```sh
python3 codex/harness.py rollback --receipt cache/review.json.receipt.json
```

The hook receipt restores the exact original config bytes for an initial installation when both recorded hashes match. It can also remove a config created by that installation. Without the receipt, uninstall removes the marked block but can leave a separator newline. That changes the file hash and the main rollback can refuse to overwrite it. With surrounding edits or an upgraded block, uninstall preserves surrounding bytes and trust records. Changed or ambiguous markers require manual review. Reopen Codex to confirm the hook state. [Codex hook review](https://learn.chatgpt.com/docs/hooks#review-and-trust-hooks)

## Verify coverage

```sh
python3 hooks/verify.py
python3 -m unittest discover -s tests -p 'test_*guard*.py'
python3 -m unittest discover -s tests -p 'test_attribution.py'
```

The pipe verifier and tests use synthetic rollouts, hook inputs and state. The tests exercise attribution isolation, guard denials, context nudges, source drift, install plan checks and uninstall behavior. Live tool interception, trust and rollout schemas depend on the local Codex version.

The attribution adapter correlates exact recorded call IDs or unique active turn IDs within eligible parent and immediate-child rollouts. It scans a bounded set of recent date folders and checks the exact transcript passed by the hook. Ambiguous or missing evidence leaves the caller unresolved, so attribution-dependent checks allow the call. The runtime periodically removes stale state. The budget counts distinct cumulative usage updates as a response proxy. Context uses the latest inclusive input count and treats usage preceding a compaction as stale.

Before enabling budget or reread, validate live parent and child attribution on the intended runtime. For a process-scoped pilot, set `attribution_probe` to true, leave `attribution_verified` false, and use a separate state directory. The probe emits hashed correlation metadata. Check distinct parent and child calls, sibling isolation, reread retry and the child-only budget. Keep the global gate off until live correlation and scoped enforcement pass, and repeat those checks after runtime or schema changes.
