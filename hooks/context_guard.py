#!/usr/bin/env python3
"""UserPromptSubmit hook — context-ceiling nudge, three tiers.

Reads the last API usage record in the session transcript (context carried =
input + cache_creation + cache_read; records where that is 0, such as API errors and
synthetic messages, are skipped) and injects one line into the turn.
Thresholds come from guard.json ("context_soft", "context_hard",
"context_critical"); the defaults below apply only if it cannot be read.

  soft ceiling (default 400k): FYI only, one line, worth considering a compact when
      the current cycle completes; work continues normally. Fires when a 100k band at or
      above the soft ceiling is first crossed (400k, 500k, ...), not on every prompt.
  hard ceiling (default 600k): compact now. Finish the current request, then stop
      and do not start new work unless the user explicitly says to keep going.
      Fires on every prompt while above it.
  critical ceiling (default 750k): pause once — do not act on that request, ask the
      user what they want (compact now / finish this piece / new check-in point) and
      follow their answer. Afterwards an FYI once per 50k so a named check-in point
      can be honored.

Quiet right after a compaction: if a `compact_boundary` record is newer than the
last usage record, the number would be stale, so nothing is printed.

Never blocks (always exit 0). Per-session band state: ~/.claude/hooks/state/context-<session>.json
(a session_id outside [A-Za-z0-9_-] is not used in a file name: the hook stays silent).
Log: ~/.claude/hooks/state/guard.log
"""
import json
import os
import re
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.expanduser("~/.claude/hooks/state")
LOG = os.path.join(STATE, "guard.log")
TAIL_BYTES = 400_000
BAND = 100_000
CRIT_BAND = 50_000


def last_context(transcript):
    """Context of the last API call, or None if unknown or a compaction is newer."""
    try:
        size = os.path.getsize(transcript)
        with open(transcript, "rb") as f:
            f.seek(max(0, size - TAIL_BYTES))
            chunk = f.read()
    except Exception:
        return None
    for raw in reversed(chunk.split(b"\n")):
        if b'"compact_boundary"' in raw and re.search(rb'"subtype":\s*"compact_boundary"', raw):
            return None
        if not re.search(rb'"type":\s*"assistant"', raw) or b'"usage"' not in raw:
            continue
        try:
            u = json.loads(raw)["message"]["usage"]
        except Exception:
            continue
        total = (u.get("input_tokens") or 0) + (u.get("cache_creation_input_tokens") or 0) + (u.get("cache_read_input_tokens") or 0)
        if not total:
            continue  # API-error / synthetic records carry all-zero usage: not a real context reading
        return total
    return None


def load_conf():
    soft, hard, crit = 400_000, 600_000, 750_000
    try:
        with open(os.path.join(HERE, "guard.json")) as f:
            c = json.load(f)
        soft = int(c.get("context_soft", soft))
        hard = int(c.get("context_hard", hard))
        crit = int(c.get("context_critical", crit))
    except Exception:
        pass
    return soft, hard, crit


def band_state(session):
    path = os.path.join(STATE, f"context-{session}.json")
    try:
        with open(path) as f:
            d = json.load(f)
        return path, int(d.get("band", 0)), int(d.get("crit_band", 0))
    except Exception:
        return path, 0, 0


def save_state(path, band, crit_band, ctx):
    try:
        os.makedirs(STATE, exist_ok=True)
        with open(path, "w") as f:
            json.dump({"band": band, "crit_band": crit_band, "ctx": ctx}, f)
    except Exception:
        pass


def log(line):
    try:
        os.makedirs(STATE, exist_ok=True)
        with open(LOG, "a") as f:
            f.write(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()) + " " + line + "\n")
    except Exception:
        pass


def main():
    try:
        data = json.load(sys.stdin)
    except Exception:
        return 0
    soft, hard, crit = load_conf()
    session = data.get("session_id")
    if not isinstance(session, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", session):
        # No safe file name for the band state; without state the tiers would repeat, so stay silent.
        log(f"SKIP context-guard: unusable session_id {str(session)[:40]!r}")
        return 0
    ctx = last_context(data.get("transcript_path") or "")
    path, last_band, last_crit = band_state(session)
    if ctx is None or ctx < soft:
        if last_band or last_crit:
            try:
                os.remove(path)
            except Exception:
                pass
        return 0
    k = ctx // 1000
    if ctx >= crit:
        crit_band = ctx // CRIT_BAND
        if not last_crit:
            save_state(path, max(last_band, ctx // BAND), crit_band, ctx)
            log(f"NUDGE context-critical session={session} ctx={ctx}")
            print(f"[context-guard] PAUSE. This thread's context is ~{k}k tokens, above the {crit // 1000}k critical ceiling. "
                  "Do not act on this request yet. Tell the user the number and ask what they want: /savepoint and compact now, "
                  "finish the current piece first, or keep going with a new check-in point (e.g. 'stop me again at 800k'). "
                  "Then follow their answer for the rest of this thread.")
            return 0
        if crit_band > last_crit:
            save_state(path, max(last_band, ctx // BAND), crit_band, ctx)
            log(f"NUDGE context-critical-band session={session} ctx={ctx}")
            print(f"[context-guard] FYI: context is now ~{k}k tokens. Honor what the user decided at the last check-in "
                  "(continue, or stop at the point they named); if they named a point at or below this, pause and ask again.")
        return 0
    if ctx >= hard:
        log(f"NUDGE context-hard session={session} ctx={ctx}")
        print(f"[context-guard] This thread's context is ~{k}k tokens, above the {hard // 1000}k hard ceiling. "
              "Every call re-reads all of it. Tell the user the number first. Finish the current request, then STOP: "
              "do not start further work in this thread; recommend /savepoint followed by compact (or a fresh thread). "
              "Continue past that only if the user explicitly says to keep working at this size.")
        return 0
    band = ctx // BAND
    if band <= last_band:
        return 0
    save_state(path, band, last_crit, ctx)
    log(f"NUDGE context-soft session={session} ctx={ctx} band={band}")
    print(f"[context-guard] FYI: this thread's context is ~{k}k tokens. Mention it to the user in one line "
          "(no recommendation needed) as something worth considering when the current cycle completes. "
          "Then continue with their request as normal.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
