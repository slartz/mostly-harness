# Codex harness

Use this directory to preview the instructions Codex will read, inspect the exact changes a local installation would make, and roll them back using a receipt. Run the commands below from the **Git repository root** on a POSIX system with Git and Python 3.11 or later. Keep the checkout available if you use its skill or hook definitions.

## Preview the instructions

The harness assumes the default Codex layout, `~/.codex`, and ignores `CODEX_HOME`. The `--home` option takes the parent of `.codex`. If your client uses a custom location, compare its path with the target in the plan before applying. Use an existing, disposable home directory for your first preview. The shared rules in your checkout must match the bytes committed at its current revision.

```sh
trial_home=$(mktemp -d)
trial_home=$(cd "$trial_home" && pwd -P)
python3 codex/harness.py plan --home "$trial_home" --instructions-only \
  --out cache/review.json --rendered-out cache/review.AGENTS.md --diff-out cache/review.diff
python3 codex/check_shared_sources.py --plan cache/review.json
```

Read the rendered Markdown, the diff, and the plan's target path before applying. Each preview requires fresh output filenames. For a plan against your own installation, omit `--home` when creating it. A plan stays bound to its original home. An existing instruction file with an unrecognized managed header or local edits can block a plan.

The renderer concatenates `rules/shared.md` from the repository root, `codex/rules.md`, and `codex/hooks/instruction-fallback.md`. It hashes the payload, adds its managed header and checks the UTF-8 size of the whole file. The maximum accepted size is **32,767 bytes**. Leave room for project-specific guidance when preparing repository instructions. [Codex instruction discovery and limits](https://developers.openai.com/codex/guides/agents-md)

## Apply and roll back

After reviewing the plan, these commands exercise installation and reversal against the home recorded above.

```sh
python3 codex/harness.py apply --plan cache/review.json
python3 codex/harness.py rollback --receipt cache/review.json.receipt.json
```

Apply rechecks source and target hashes. Rollback restores each target that still matches its installed state and skips targets already restored. If a target has changed, it reports the path and exits unsuccessfully after restoring the other eligible targets. Review the changed file before retrying with the same receipt. Keep the plan and receipt private. For a full preview, omit `--instructions-only`, `--rendered-out`, and `--diff-out`, and choose a fresh plan filename. Review the model and effort, agent enablement, three-worker limit, three role files, and savepoint link before applying. `codex/harness.py status --home "$trial_home"` checks the full installation.

## Enable agentcomms in Codex

Link the Codex wrapper from the Git repository root. Check that there is no existing entry at `~/.agents/skills/agentcomms` before running these commands.

```sh
mkdir -p "$HOME/.agents/skills"
ln -s "$(pwd -P)/codex/skills/agentcomms" "$HOME/.agents/skills/agentcomms"
```

Open a fresh Codex chat and check that `$agentcomms` appears in the skill picker. Keep the checkout available so the wrapper can verify and load the protocol and helper from the repository root.
Open the joining Codex chat in the project that owns the session folder.

## Files and host requirements

| Files under this directory | Purpose |
| --- | --- |
| `harness.py`, `rules.md`, `check_shared_sources.py` | Render instructions, record Git provenance, verify reviewed shared inputs, and manage scoped installations. |
| `model_contract.py`, `config.fragment.toml`, `agents/*.toml` | Define the model IDs, reasoning effort, worker limit and role instructions. Verify your client and account support the selected models. |
| `skills/savepoint/` | Codex adaptation of the repository's savepoint workflow. A full plan links to this checkout. |
| `skills/agentcomms/` | Codex adaptation of the repository's local agent collaboration protocol. Use the separate link above to enable it. |
| `hooks/` | Guard policy, instruction appendix, event handlers, caller attribution, installer, and verification. See the [guard guide](hooks/README.md) for coverage, hook trust, backup and recovery. |
| `init_project.py` | Preview a new project from the repository templates. Review the printed apply command before creating the files. |
| `verify_runtime.py` | Inspect a compatible Codex app server. Run with `--help` to select a binary and checks. |
| `tests/` | Exercise the exported tools with disposable projects and homes. From this directory run `python3 -m unittest discover -s tests -v`. |

The core harness uses POSIX file locking and symbolic links. The hooks depend on the client's event format and trust mechanism. Inspecting a config or passing a fixture test cannot establish that a particular client dispatches a role or invokes a hook. Recheck on the client you intend to use.

## Using the instructions in Codex Cloud

For a single project, take the instructions-only preview above, review the portable rules you want, and commit those alongside the project's own instructions in its root `AGENTS.md`. Start a fresh cloud task in that project and ask which instruction files it loaded. This also works for a project that already has an `AGENTS.md`: merge the selected rules so its existing guidance is preserved. References to tools in this harness need the checkout to be available at the paths you describe.

For several projects, a reusable cloud environment can check out the harness alongside the working repositories. That makes its files available. Automatic project instruction discovery follows the working repository's directory hierarchy, so choose explicitly how each project receives the reviewed rules. Desktop role dispatch, installed skills, and trusted hooks require separate verification in the chosen environment. [Cloud environments](https://learn.chatgpt.com/docs/environments/cloud-environments) · [AGENTS.md discovery](https://learn.chatgpt.com/docs/agent-configuration/agents-md)
