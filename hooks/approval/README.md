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
| **Signed tokens** (optional) | `approve_capture.py`, `approve_verify.py`, `approval_keygen.sh` | a key pair and one settings entry | `UserPromptSubmit` hook that writes a signed token when the owner types `approve <keyword>`; a verifier the other side can run. Useful only when the receiving side wants to check for itself. |

The gate is the one to start with. The signed tokens add nothing on this side once the gate is on.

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
  backslash or a line continuation split the word. A flag built from a shell variable or a command
  substitution is not followed.
- A typed approval is not spent by the gate: it stays usable until the owner types something else or
  30 minutes pass. Single use is enforced on the receiving side by `comms.py approved` and `done`.
- Every pass and every block writes one line to `~/.claude/hooks/state/approval.log`.

### The settings entry

In the `PreToolUse` list in `~/.claude/settings.json`:

```json
{"matcher": "Bash", "hooks": [{"type": "command", "timeout": 10,
  "command": "[ -f ~/claude-harness/hooks/approval/approve_gate.py ] || exit 0; exec python3 ~/claude-harness/hooks/approval/approve_gate.py"}]}
```

Tested live on 2026-11-27: a relay-shaped command without a typed approval was blocked with the phrase
to type. Seen live on 2026-11-30: the gate passed a typed `approve commit` and a typed `approve push`.
To remove the gate, delete this entry.

## What it stops, and what it does not

- **Stops:** an agent relaying an approval nobody typed, by confusion or because a message, a file or
  another agent told it to; and approval text that arrives from a subagent, another session or a
  scheduled task.
- **Does not stop:** an agent that deliberately works around it, for example by writing the message
  file without the script, building the flag from a shell variable, hiding the command inside
  another script, or editing the transcript.
  Everything under the user's account is writable by the agent's shell. A control the agent cannot cross
  sits elsewhere: branch protection or required review on the git host, push credentials kept off the
  machine, or the sandbox.
- **Does not cover the other side.** The receiving agent still trusts what was relayed, unless signed
  tokens are set up and it has a verifier.
- **The receiving tool's own review still has the last word.** Live tests on 2026-11-30, with Codex as
  the receiving side: a relayed `commit` worked, and a relayed `push` to a private repository worked
  end to end. The gate passed the typed approval, the receiving agent checked the repository's
  visibility itself, its `comms.py approved` check succeeded, its host's automatic approval review
  allowed the command, and it recorded the use. An earlier attempt had been refused by that same
  review before Git ran: the destination had been described to it, wrongly, as a public repository,
  so it treated the push as a publication and would not accept an approval it could only see in a
  relayed file. State a destination's visibility from a check (`gh repo view --json visibility`), not
  from its name, and expect a receiving tool to refuse a relayed approval for anything it considers
  publishing. Not tested: a relayed push to a repository that really is public, and whether a signed
  token would change that review's answer.
- **Depends on undocumented transcript fields** (`origin.kind`, `queued_command`). Checked against a real
  transcript on 2026-11-27. If a Claude Code update changes them, the gate blocks and says so; it does
  not fail open.

## Signed tokens (optional)

A prompt that arrives from a scheduled task, a background subagent or another session fires the same
hook event as a typed one, but its transcript record says so, and no token is written.

1. Create the key. Without a passphrase:

   ```bash
   ~/claude-harness/hooks/approval/approval_keygen.sh
   ```

   With a passphrase (asked for in a dialog at every approval; then an agent cannot use the key):

   ```bash
   ~/claude-harness/hooks/approval/approval_keygen.sh --passphrase
   ```

2. Add the hook to `~/.claude/settings.json`, as an entry in the `UserPromptSubmit` list (if the list
   already has an entry, its inner object can go into that entry's `hooks` array instead). The timeout
   is longer than usual because of the passphrase dialog:

   ```json
   {"hooks": [{"type": "command", "timeout": 90,
     "command": "[ -f ~/claude-harness/hooks/approval/approve_capture.py ] || exit 0; exec python3 ~/claude-harness/hooks/approval/approve_capture.py"}]}
   ```

3. Test in a new session: type `approve test`. Expect a line of context naming a token file. Then:

   ```bash
   python3 ~/claude-harness/hooks/approval/approve_verify.py <token file> --keyword test
   ```

   Not yet tested on a live session: whether the transcript record exists when the hook runs (the hook
   waits up to two seconds for it), and whether the passphrase dialog appears from a hook process.

Using a token in a session: the side the owner spoke to posts the approval with the token; the other
side checks both before acting:

```
comms.py owner SESSION --agent NAME --open 0 --summary "…" --approve push --target <revision> --token-file <token file>
comms.py approved SESSION push --agent PEER          # prints the approval number, the target and the token file
approve_verify.py SESSION/TOKEN-NNN.json --keyword push
comms.py done SESSION --agent PEER --approval NNN --keyword push --result "pushed abc1234"
```

The other tool needs the public key (`~/.claude/hooks/approval-pub.pem`) and its own verifier.

## Tests

`python3 -m unittest tests.test_approval tests.test_approval_gate` (throwaway keys and transcripts, no
Keychain, no dialog).
