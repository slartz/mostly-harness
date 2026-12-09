# Approvals for `agentcomms` (`hooks/approval/`)

Two optional hooks. Nothing here runs until you add an entry to `~/.claude/settings.json`;
`hooks/install.py` does not wire them.

## What it is for

In an `agentcomms` session the owner can approve a named operation in one session ("approve push") and
have the other session act on it. The agent in the session he typed in relays it with
`comms.py owner … --approve push`. Two independent pieces make that relay harder to get wrong:

| Piece | File | Needs | What it does |
|-------|------|-------|--------------|
| **The gate** | `approve_gate.py` | one settings entry | `PreToolUse` hook on Bash. Blocks `comms.py owner … --approve <keyword>` unless the owner's latest typed message in this session is exactly `approve <keyword>`, at most 30 minutes old. No key, no password. |
| **Signed tokens** (optional, experimental) | `approve_capture.py`, `approve_verify.py`, `approval_keygen.sh` | a key pair and one settings entry | `UserPromptSubmit` hook that writes a signed token when the owner types `approve <keyword>`; a verifier the other side can run. Useful only when the receiving side wants to check for itself. |

The gate is the one to start with, and the part in use. Signed tokens are experimental: they are covered
by tests with throwaway keys but have never run on a live session. They add nothing on this side once the
gate is on.

## The gate

- **Passes** when the owner's most recent typed message is `approve <keyword>` (case, emoji and
  punctuation at the ends are ignored; "don't approve push yet" and "approve push and commit" do not
  count). It may be a message of its own or one sent while the agent was working.
- **Blocks** when the latest typed message is anything else, when the text came from a subagent, a
  scheduled task or another session (the transcript records the source), when it is older than 30
  minutes, when a subagent tries to post the approval, or when the keyword in the command is not
  written literally.
- **Ignores** every other command, including `gh pr review --approve` and messages that only mention
  `--approve` in their text.
- **Flag spellings.** The gate recognises `--approve` and every prefix of it down to `--ap`, each also
  as `<flag>=<keyword>`. The helper refuses abbreviated options, so only the full flag creates an
  approval. The flag is recognised when it is written in the command, including when quotes, a
  backslash or a line continuation split the word, and inside a command string the shell runs: the
  string after `sh -c` (also `bash`, `zsh`, `dash`, `ksh`) and the words after `eval`, three levels
  deep. A flag built from a shell variable or a command substitution is not followed, nor is one in
  a script file or passed to another interpreter or a remote shell (`python -c`, `ssh host …`).
- A typed approval is not spent by the gate: it stays usable until the owner types something else or
  30 minutes pass. Single use is enforced on the receiving side by `comms.py approved` and `done`.
- Every pass and every block writes one line to `~/.claude/hooks/state/approval.log`.

### The settings entry

In the `PreToolUse` list in `~/.claude/settings.json`. `<harness>` stands for the checkout path:
replace it with the absolute path, written out, and keep the single quotes around each file path.
They make a path with a space work, and `~` and `$HOME` are not expanded inside them:

```json
{"matcher": "Bash", "hooks": [{"type": "command", "timeout": 10,
  "command": "[ -f '<harness>/hooks/approval/approve_gate.py' ] || exit 0; exec python3 '<harness>/hooks/approval/approve_gate.py'"}]}
```

Seen working on a live session: a relay-shaped command without a typed approval is blocked with the
phrase to type, and a typed `approve commit` or `approve push` lets the relay through.
To remove the gate, delete this entry.

## What it stops, and what it does not

- **Stops:** an agent relaying an approval nobody typed, by confusion or because a message, a file or
  another agent told it to; and approval text that arrives from a subagent, another session or a
  scheduled task.
- **Does not stop:** an agent that deliberately works around it, for example by writing the message
  file without the script, building the flag from a shell variable or a command substitution,
  hiding the command inside a script file, passing it to another interpreter or a remote shell
  (`python -c`, `ssh host …`), editing the transcript, or a crafted `$(( ))` with a quoted `)` that
  makes a later `<<` look like a heredoc, so the lines after it are not checked (the gate's scan does
  not follow quotes there). A command string given to `sh -c` (and
  the other shells above) or to `eval` is checked like the command itself.
  Everything under the user's account is writable by the agent's shell. A control the agent cannot cross
  sits elsewhere: branch protection or required review on the git host, push credentials kept off the
  machine, or the sandbox.
- **Does not cover the other side.** The receiving agent still trusts what was relayed, unless signed
  tokens are set up and it has a verifier.
- **The receiving tool's own review still has the last word.** Seen working on live sessions, with
  Codex as the receiving side: a relayed `commit`, and a relayed `push` to a private repository end
  to end. The gate passed the typed approval, the receiving agent checked the repository's
  visibility itself, its `comms.py approved` check succeeded, its host's automatic approval review
  allowed the command, and it recorded the use. The same review refuses a push before Git runs when
  the destination is described to it as a public repository: it treats the push as a publication
  and will not accept an approval it can only see in a relayed file. State a destination's visibility from a check (`gh repo view --json visibility`), not
  from its name, and expect a receiving tool to refuse a relayed approval for anything it considers
  publishing. Not tested: a relayed push to a repository that really is public, and whether a signed
  token would change that review's answer.
- **Depends on undocumented transcript fields** (`origin.kind`, `queued_command`), checked against a
  real transcript. The gate reads the last 2 MB of the transcript and skips every line that is not a
  JSON object, every record that is not a `user` record with text content or a `queued_command`
  attachment, and every record whose `origin.kind` is not `human` (a missing `origin` included). The
  last record left is the owner's latest typed message. It blocks when no record is left, when that
  record's text is not `approve <keyword>`, or when its timestamp is missing or invalid. So if a
  Claude Code update changes these fields so that no typed message is recognised, every relay is
  blocked. If it changes them so that only newer typed messages go unrecognised, an older `approve
  <keyword>` that is still under 30 minutes old counts as the latest and lets the relay through.

## Signed tokens (optional)

A prompt that arrives from a scheduled task, a background subagent or another session fires the same
hook event as a typed one, but its transcript record says so, and no token is written.

1. Create the key. Without a passphrase:

   ```bash
   ~/mostly-harness/hooks/approval/approval_keygen.sh
   ```

   With a passphrase (asked for in a dialog at every approval; then an agent cannot use the key):

   ```bash
   ~/mostly-harness/hooks/approval/approval_keygen.sh --passphrase
   ```

2. Add the hook to `~/.claude/settings.json`, as an entry in the `UserPromptSubmit` list (if the list
   already has an entry, its inner object can go into that entry's `hooks` array instead). The timeout
   is longer than usual because of the passphrase dialog, and `<harness>` is replaced as in the
   gate's entry:

   ```json
   {"hooks": [{"type": "command", "timeout": 90,
     "command": "[ -f '<harness>/hooks/approval/approve_capture.py' ] || exit 0; exec python3 '<harness>/hooks/approval/approve_capture.py'"}]}
   ```

3. Test in a new session: type `approve test`. Expect a line of context naming a token file. Then:

   ```bash
   python3 ~/mostly-harness/hooks/approval/approve_verify.py <token file> --keyword test
   ```

   Not yet tested on a live session: whether the transcript record exists when the hook runs (the hook
   waits up to two seconds for it), and whether the passphrase dialog appears from a hook process.

Using a token in a session: the side the owner spoke to posts the approval with the token; the other
side checks both before acting. The target names both the revision and the destination. The helpers
are not on `PATH`: `comms.py` is in the `agentcomms` skill folder (shown where Claude Code links it; the
other tool uses its own path), and `<harness>` is your checkout of this repository.

```
python3 ~/.claude/skills/agentcomms/scripts/comms.py owner SESSION --agent NAME --open 0 --summary "…" --approve push --target "abc1234 to origin main" --token-file <token file>
python3 ~/.claude/skills/agentcomms/scripts/comms.py approved SESSION push --agent PEER   # prints the approval number, the target and the token file
python3 <harness>/hooks/approval/approve_verify.py SESSION/TOKEN-NNN.json --keyword push
python3 ~/.claude/skills/agentcomms/scripts/comms.py done SESSION --agent PEER --approval NNN --keyword push --result "pushed abc1234 to origin main"
```

The other tool needs the public key (`~/.claude/hooks/approval-pub.pem`) and its own verifier.

## Tests

`python3 -m unittest tests.test_approval tests.test_approval_gate` (throwaway keys and transcripts, no
Keychain, no dialog).
