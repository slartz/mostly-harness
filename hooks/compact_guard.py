#!/usr/bin/env python3
"""PreCompact hook (matchers auto and manual): hold an automatic compaction when this session has
work with no savepoint.

  compact_guard.py check   (default, synchronous) decides allow/block, records the decision in
                           ~/.claude/hooks/state/compact-decision-<session>.json and logs it. In mode
                           "block" it blocks (exit 2) or adds instructions for the summary (stdout);
                           in mode "log" it only records what it would do, except that a recent
                           savepoint's instructions go on stdout in both modes.
  compact_guard.py rewake  (asyncRewake) after a block, wakes the session to run the savepoint skill.

In a folder that is not a project (and not mapped to one) no savepoint is possible: an idle
session's automatic compaction, or an active one's inside the active range, is held all the same
and the held marker compact-held-<session> tells idle_timer.py to notify the owner on his next prompt.

An automatic compaction let through on an idle session leaves the marker compact-waiting-<session>:
Claude Code should have a summary waiting, which a /compact typed first would throw away. Unless mode is
"off", the first such manual compaction is held once (exit 2, with a notice) when the session has
been idle for waiting_after_minutes; a manual compaction that goes through removes the marker.
Otherwise a manual compaction with no recent savepoint is held in mode "block" (only logged in "log") unless the first word typed after /compact is one of
manual_override ("/compact anyway"); other typed text does not bypass it. In modes "log" and "block"
(not "off"), if the project has a recent savepoint and the owner typed no instructions after
/compact (an override word aside), the savepoint's instructions go on stdout. Every prompt printed on stdout ends with a proof marker
("compact-guard <trigger> <YYYY-MM-DD HH:MM>").

Configuration: the compact_guard section of idle.json (or $IDLE_CONF). See IDLE.md. Any error exits 0.
"""
import json
import os
import sys
import time
from datetime import datetime

import idle_lib as L

SCRIPT = "compact_guard"
BLOCK_MSG = "Compaction held: this session has work with no savepoint. Run /savepoint, then compact."
NOT_PROJECT_MSG = ("Compaction held: this folder is not an initialized project, so no savepoint is possible. "
                   "Type /compact {word} to compact without one.")
MANUAL_BLOCK_MSG = ("Compaction held: no savepoint since the last work in this session. Run /savepoint first, or "
                    "type /compact {word} to compact without one.")
MANUAL_NOT_PROJECT_MSG = ("Compaction held: this folder is not an initialized project, so no savepoint is possible. "
                          "Type /compact {word} to compact, or set the project up first (JOURNAL.md) while the "
                          "context is still here.")
POST_MSG = ('A savepoint was taken before this compaction. Preserve in full detail the current task state, active '
            'constraints and in-flight items{threads}. Include the exact line "post-savepoint {files}" in the summary. '
            'On resume, re-read cache/sessions/{newest}{older}, then run its "Confirm before acting" checks and '
            'reconcile any drift with the user before continuing.')
THREADS_MAX = 2000
PROMPT_MAX = 9000
SAVEPOINT_MAX = 262144
NO_SAVEPOINT_MSG = ('No savepoint was taken before this compaction. Include the exact line "no-savepoint compaction" '
                    'in the summary. Preserve in full detail: the current task and its state, decisions and their '
                    'reasons, files touched, next steps, open threads, and running agents or background tasks with '
                    'their ids.')
WAITING_MSG = ("Compaction held once: a summary written while you were away (about {hm}) should be waiting. Send any "
               "message to continue from it; if it is there, that costs nothing extra. Type /compact again to compact "
               "the full conversation now.")
MARKER = ' Also include the exact line "compact-guard {trigger} {at}" in the summary.'
REWAKE_MSG = ("[idle-timer savepoint] An automatic compaction was held because this session has work with no "
              "savepoint. The owner set this guard up (hooks/compact_guard.py). Run the savepoint skill now{target}, "
              "unattended: commit the doc updates, do not push, ask no questions, keep the report short. Do not "
              "compact, but end the report with the skill's compact prompt.")


def read_savepoint(path, project):
    """The savepoint's lines; [] when path is not a savepoint (idle_lib.is_savepoint) or is over SAVEPOINT_MAX bytes."""
    if not L.is_savepoint(path, project):
        return []
    with open(path, "rb") as f:
        raw = f.read(SAVEPOINT_MAX + 1)
    return [] if len(raw) > SAVEPOINT_MAX else raw.decode("utf-8").splitlines()


def front_list(path, key, project):
    """A one-line `key: [a, b]` list from the savepoint's frontmatter, as written; [] if missing or unreadable."""
    try:
        lines = read_savepoint(path, project)
        if lines[0].strip() == "---":
            for line in lines[1:]:
                if line.strip() == "---":
                    break
                if line.startswith(key + ":"):
                    raw = line[len(key) + 1:].strip()
                    if raw.startswith("[") and raw.endswith("]"):
                        items = [i.strip().strip("'\"") for i in raw[1:-1].split(",")]
                        return [i for i in items if i]
    except Exception:
        pass
    return []


def stored_prompt(path, project):
    """The text under the savepoint's `## Compact prompt` heading (inside its code fence if it has one), or ""."""
    try:
        lines = read_savepoint(path, project)
        start = next(i for i, line in enumerate(lines) if line.strip().lower() == "## compact prompt") + 1
    except Exception:
        return ""
    body = []
    for line in lines[start:]:
        if line.startswith("## "):
            break
        body.append(line)
    fences = [i for i, line in enumerate(body) if line.strip().startswith("```")]
    if len(fences) >= 2:
        body = body[fences[0] + 1:fences[1]]
    return "\n".join(body).strip()[:PROMPT_MAX]


def post_message(path, project):
    """The compact prompt the savepoint stored in its summary; a generic one built from the frontmatter if it stored none."""
    stored = stored_prompt(path, project)
    if "post-savepoint" in stored:
        return stored
    files = front_list(path, "chain", project)[::-1] or [os.path.basename(path)]
    older = f" (and {', '.join(files[1:])})" if len(files) > 1 else ""
    threads = ", ".join(front_list(path, "open-threads", project))[:THREADS_MAX]
    threads = f", including these open threads: {threads}" if threads else ""
    return POST_MSG.format(threads=threads, files=", ".join(files), newest=files[0], older=older)


def marked(text, data):
    """text with the proof marker: a line found nowhere in the conversation, so its presence in a
    summary shows that Claude Code used this hook's stdout."""
    return text + MARKER.format(trigger=data.get("trigger"), at=datetime.now().strftime("%Y-%m-%d %H:%M"))


def override_words(g):
    words = g["manual_override"] if isinstance(g["manual_override"], list) else []
    return [w for w in words if isinstance(w, str) and w.strip()]


def split_override(data, words):
    """(override word given, own text): the text typed after /compact, less a leading override word, stripped."""
    own = data.get("custom_instructions")
    own = own.strip() if isinstance(own, str) else ""
    parts = own.split(None, 1)
    if parts and parts[0].lower() in {w.strip().lower() for w in words}:
        return True, parts[1] if len(parts) > 1 else ""
    return False, own


def is_idle(a, g):
    return a["last_time"] is not None and time.time() - a["last_time"] >= g["idle_minutes"] * 60


def not_twice(marker, g):
    """True, and the marker written, unless an active session was blocked within not_twice_minutes."""
    st = L.file_stat(marker)
    if st is None or time.time() - st[0] > g["not_twice_minutes"] * 60:
        L.write_file(marker, str(time.time()))
        return True
    return False


def waiting_hold(data, session, g, mode, override):
    """("hold", local time the waiting summary was written, idle seconds) when this manual compaction is to be
    held once, the marker then marked warned; ("again", the savepoint stored in the marker or None) for the
    /compact after a hold; else None. The marker is removed when stale or already warned. A /compact with an
    override word is not held."""
    if data.get("trigger") != "manual" or mode == "off" or not g["hold_manual_once"] or L.is_subagent(data):
        return None
    path = L.waiting_path(session)
    try:
        with open(path) as f:
            m = json.load(f)
        stale = L.new_activity(data.get("transcript_path") or "", int(m["offset"]), skip_commands=True)[1]
        if stale or m.get("warned"):
            L.remove(path)
            sp = m.get("savepoint")
            return None if stale else ("again", sp if isinstance(sp, str) else None)
        if override:
            return None
        idle = time.time() - float(m["last_time"])
        if idle < g["waiting_after_minutes"] * 60:
            return None
        hm = datetime.fromtimestamp(float(m["time"])).strftime("%H:%M")
    except Exception:
        return None
    m["warned"] = True
    L.write_file(path, json.dumps(m))
    return "hold", hm, idle


def decide(data, session, project, g, t, mode, after_hold=False):
    """(action, reason, context, idle seconds, analysis). after_hold: the /compact after a waiting-summary hold,
    which is deliberate and not held for want of a savepoint."""
    trigger = data.get("trigger")
    if trigger not in ("auto", "manual") or mode == "off" or L.is_subagent(data):
        return "allow", "not applicable", None, None, None
    transcript = data.get("transcript_path") or ""
    ctx = L.last_context(transcript)
    if trigger == "manual":
        words = override_words(g)
        override, own = split_override(data, words)
        a = L.analyse(transcript, project, t["tail_minutes"]) if project else None
        if a and a["recent"]:
            if own:
                return "allow", "manual, own instructions", ctx, None, None
            return "allow", "manual, recent savepoint", ctx, None, a
        if override:
            return "allow", "manual, override", ctx, None, None
        if words and not after_hold:
            return "block", "manual, no savepoint", ctx, None, None
        if own:
            return "allow", "manual, own instructions", ctx, None, None
        return "allow", "manual, no savepoint", ctx, None, None
    a = L.analyse(transcript, project, t["tail_minutes"])
    idle = time.time() - a["last_time"] if a["last_time"] is not None else None
    marker = L.state(f"compact-blocked-{session}")
    active = ctx is not None and g["active_block_min"] <= ctx <= g["active_block_max"]
    if not project:
        if is_idle(a, g) or (active and not_twice(marker, g)):
            return "block", "not a project", ctx, idle, a
        return "allow", "not safe to block", ctx, idle, a
    if a["recent"]:
        L.remove(marker)
        return "allow", "recent savepoint", ctx, idle, a
    if L.lock_holder(project, t["lock_stale_minutes"]) == session:
        # No not_twice here: the hold before the savepoint started already wrote its marker.
        if active:
            return "block", "savepoint in progress", ctx, idle, a
        return "allow", "savepoint in progress, outside the range", ctx, idle, a
    if is_idle(a, g):
        return "block", "idle, no savepoint", ctx, idle, a
    if active and not_twice(marker, g):
        return "block", "active, no savepoint", ctx, idle, a
    return "allow", "not safe to block", ctx, idle, a


def check(data, session, conf):
    g, t = conf["compact_guard"], conf["idle_timer"]
    mode = g["mode"]
    project = L.project_of(data, conf)
    transcript = data.get("transcript_path") or ""
    words = override_words(g)
    override, own = split_override(data, words)
    w = waiting_hold(data, session, g, mode, override)
    held = w if w and w[0] == "hold" else None
    again = w[1] if w and w[0] == "again" else None
    if held:
        action, reason, ctx, idle, a = "hold", "manual, idle summary waiting", L.last_context(transcript), held[2], None
    elif again and not own and L.is_savepoint(again, project):
        action, reason, ctx, idle, a = "allow", "manual, recent savepoint", L.last_context(transcript), None, {"savepoint": again}
    else:
        action, reason, ctx, idle, a = decide(data, session, project, g, t, mode, bool(w) and w[0] == "again")
    L.write_file(L.state(f"compact-decision-{session}.json"), json.dumps(
        {"time": time.time(), "action": action, "reason": reason, "context": ctx, "idle_seconds": idle, "mode": mode}))
    L.log(session, SCRIPT, action if mode == "block" or action != "block" else "would block", reason, ctx)
    if held:
        sys.stderr.write(WAITING_MSG.format(hm=held[1]))
        return 2
    if data.get("trigger") == "manual" and reason != "not applicable" and not (action == "block" and mode == "block"):
        # This compaction recomputes the conversation, so no idle summary is left waiting.
        L.remove(L.waiting_path(session))
    if data.get("trigger") == "auto" and reason != "not applicable":
        if (mode != "block" or action != "block") and is_idle(a, g):
            L.write_file(L.waiting_path(session), json.dumps({"time": time.time(), "last_time": a["last_time"],
                                                               "offset": (L.file_stat(transcript) or (0, 0))[1],
                                                               "warned": False,
                                                               "savepoint": a["savepoint"] if a["recent"] else None}))
        else:
            L.remove(L.waiting_path(session))
    if reason in ("manual, recent savepoint", "recent savepoint"):
        print(marked(post_message(a["savepoint"], project), data))
        return 0
    word = (words or ["anyway"])[0]
    if reason == "manual, override" and mode == "block" and not own:
        print(marked(NO_SAVEPOINT_MSG, data))
        return 0
    if reason.startswith("manual") and action == "block" and mode == "block":
        # The owner is at the keyboard: no held marker, and rewake ignores a manual decision.
        sys.stderr.write((MANUAL_BLOCK_MSG if project else MANUAL_NOT_PROJECT_MSG).format(word=word))
        return 2
    if reason.startswith("manual"):
        return 0
    if mode != "block":
        return 0
    if action == "block" and not project:
        L.write_file(L.held_path(session), str(time.time()))
        sys.stderr.write(NOT_PROJECT_MSG.format(word=word))
        return 2
    if action == "block":
        sys.stderr.write(BLOCK_MSG)
        return 2
    if a is None:
        return 0
    print(marked(NO_SAVEPOINT_MSG, data))
    return 0


def rewake(data, session, conf):
    g, t = conf["compact_guard"], conf["idle_timer"]
    if g["mode"] != "block":
        return 0
    time.sleep(float(g["rewake_seconds"]))
    try:
        with open(L.state(f"compact-decision-{session}.json")) as f:
            d = json.load(f)
        fresh = time.time() - float(d["time"]) <= float(g["rewake_seconds"]) + 30
    except Exception:
        return 0
    if not fresh or d.get("action") != "block" or str(d.get("reason")).startswith("manual"):
        return 0
    project = L.project_of(data, conf)
    if not project or L.is_subagent(data):
        return 0
    a = L.analyse(data.get("transcript_path") or "", project, t["tail_minutes"])
    if a["recent"]:
        L.log(session, SCRIPT, "rewake skipped", "recent savepoint")
        return 0
    if L.lock_holder(project, t["lock_stale_minutes"]):
        L.log(session, SCRIPT, "rewake skipped", "lock held")
        return 0
    if not L.take_lock(project, session, t["lock_stale_minutes"])[0]:
        return 0
    if is_idle(a, g):
        L.write_file(L.quiet_path(session), str(time.time()))
    L.log(session, SCRIPT, "wake savepoint", "compaction held", d.get("context"))
    sys.stderr.write(REWAKE_MSG.format(target=L.target(data, project)))
    return 2


def main():
    try:
        data = L.read_input()
        conf = L.load_conf()
        if data is None or conf is None:
            return 0
        session = L.session_of(data)
        if not session:
            return 0
        if (sys.argv[1] if len(sys.argv) > 1 else "check") == "rewake":
            return rewake(data, session, conf)
        return check(data, session, conf)
    except Exception:
        return 0


if __name__ == "__main__":
    sys.exit(main())
