#!/usr/bin/env python3
"""Idle savepoint timer. Stop (run with asyncRewake) and UserPromptSubmit hook.

Stop arms a timer for this session. If the session stays idle for delay_minutes (no new
main-chain user or assistant record in the transcript) and has
work with no savepoint, it wakes the session (exit 2) to run the savepoint skill; once a
savepoint is recent it wakes it a few times during work hours to keep the cache warm.
A session whose entrypoint is in skip_entrypoints (headless runs by default) is not armed.
UserPromptSubmit clears the quiet marker and this session's project lock when the user types,
and the waiting marker compact-waiting-<session> unless the prompt starts with /compact;
if compact_guard.py held a compaction because the folder is not a project, it removes that marker
and prints one notice line on stdout (the only case in which this script prints on stdout).
Each tick and deferred wake gives the model the one line to reply with.
Configuration: idle.json beside this script (or $IDLE_CONF). Log: ~/.claude/hooks/state/idle.log.
See IDLE.md. Any error exits 0.
"""
import os
import sys
import time
import uuid
from datetime import datetime, timedelta

import idle_lib as L

SCRIPT = "idle_timer"
SAVEPOINT_MSG = ("[idle-timer savepoint] This session has been idle for {n} minutes and has work with no savepoint. "
                 "The owner set this timer up (hooks/idle_timer.py). Run the savepoint skill now{target}, unattended: "
                 "commit the doc updates, do not push, ask no questions, keep the report short. Do not compact, but end "
                 "the report with the skill's compact prompt so the owner can paste it when he returns. "
                 "If a step needs the owner's decision, skip it and say so in the report.")
SAVEPOINT_NOTE = " Put this line just above the compact prompt: {note}"
REPLY = "Reply with exactly this one line and nothing else, and call no tools: "
TICK_MSG = "[idle-timer tick {k}/{m}] The owner is away; this keeps the session's cache warm. " + REPLY + "{line}"
TICK_LINE = "Idle timer {hm}: kept warm ({k} of {m}), nothing changed."
LAST_TICK_LINE = "Idle timer {hm}: kept warm ({k} of {m}, last), nothing changed. {note}"
WAITING_NOTE = ("A summary should be waiting from about {hm} if the computer stays awake: send any message to "
                "continue from it, no need for /compact.")
SMALL_NOTE = "This session is under {n}k, so it will not be compacted while idle."
HELD_NOTICE = ("[idle-timer notice] An automatic compaction of this session was held: its folder is not an "
               "initialized project, so no savepoint is possible. Tell the owner in one line that /compact anyway "
               "compacts it, and that initializing the project (JOURNAL.md) lets the timer save it.")
DEFERRED_MSG = ("[idle-timer deferred] Another session is saving this project; this one will be saved in about "
                "{r} minutes. " + REPLY + "Idle timer {hm}: another session is saving this project, retry in {r} min.")


def read(path):
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return None


def compact_min(c, env):
    """Context from which Claude Code compacts an idle session: the env variable, else the config key."""
    try:
        return int(env.get("CLAUDE_CODE_IDLE_COMPACT_MIN_TOKENS"))
    except (TypeError, ValueError):
        return int(c.get("idle_compact_min", 200000))


def none_after(now, done, c):
    """True when no idle wake follows this one: done of ticks used, or the next falls outside work hours."""
    nxt = now + timedelta(minutes=float(c["delay_minutes"]))
    return done >= c["ticks"] or not L.in_work_hours(nxt, c["work_hours"])


def note(now, ctx, c, minimum):
    if ctx is not None and ctx >= minimum:
        at = now + timedelta(minutes=float(c["compact_after_minutes"]))
        return WAITING_NOTE.format(hm=at.strftime("%H:%M"))
    return SMALL_NOTE.format(n=minimum // 1000)


def tick_line(now, k, ctx, c, minimum):
    if none_after(now, k, c):
        return LAST_TICK_LINE.format(hm=now.strftime("%H:%M"), k=k, m=c["ticks"], note=note(now, ctx, c, minimum))
    return TICK_LINE.format(hm=now.strftime("%H:%M"), k=k, m=c["ticks"])


def savepoint_msg(now, n, target, ctx, c, minimum):
    msg = SAVEPOINT_MSG.format(n=n, target=target)
    if none_after(now, 0, c):
        msg += SAVEPOINT_NOTE.format(note=note(now, ctx, c, minimum))
    return msg


def wake(session, kind, msg, ctx):
    L.write_file(L.quiet_path(session), str(time.time()))
    L.log(session, SCRIPT, f"wake {kind}", "idle", ctx)
    sys.stderr.write(msg)
    return 2


def prompt_submit(data, session, conf):
    prompt = str(data.get("prompt") or "")
    if "[idle-timer " in prompt:
        return 0
    if not prompt.lstrip().startswith("/compact"):
        L.remove(L.waiting_path(session))
    quiet = L.remove(L.quiet_path(session))
    project = L.project_of(data, conf)
    released = bool(project) and L.release_lock(project, session)
    if quiet or released:
        L.log(session, SCRIPT, "reset", "typed prompt")
    if L.remove(L.held_path(session)):
        L.log(session, SCRIPT, "notice", "compaction held, not a project")
        print(HELD_NOTICE)
    return 0


def stop(data, session, project, c):
    L.release_lock(project, session)
    token = uuid.uuid4().hex
    token_path = L.state(f"idle-timer-{session}.token")
    L.write_file(token_path, token)
    next_path = L.state(f"idle-timer-{session}.next")
    delay = float(c["retry_minutes"] if L.remove(next_path) else c["delay_minutes"])
    L.log(session, SCRIPT, "armed", f"{delay:g} min")
    transcript = data.get("transcript_path") or ""
    deadline = time.time() + delay * 60
    time.sleep(min(float(c["settle_seconds"]), delay * 30))
    before = L.file_stat(transcript)
    offset = before[1] if before else 0
    while True:
        if read(token_path) != token:
            L.log(session, SCRIPT, "exit", "superseded")
            return 0
        cur = L.file_stat(transcript)
        if cur != before:
            found = cur is None or cur[1] < offset
            if not found:
                offset, found = L.new_activity(transcript, offset)
            if found:
                L.log(session, SCRIPT, "exit", "transcript changed")
                return 0
            before = cur
        left = deadline - time.time()
        if left <= 0:
            break
        time.sleep(min(float(c["poll_seconds"]), left))

    ctx = L.last_context(transcript)
    if ctx is None or ctx < c["min_context"]:
        L.log(session, SCRIPT, "exit", "small", ctx)
        return 0
    a = L.analyse(transcript, project, c["tail_minutes"])
    now = datetime.now()
    minimum = compact_min(c, os.environ)
    if not a["recent"]:
        if a["savepoint_attempts"] >= c["max_savepoint_attempts"]:
            L.log(session, SCRIPT, "exit", "gave up", ctx)
            return 0
        taken, _ = L.take_lock(project, session, c["lock_stale_minutes"])
        if not taken:
            if a["deferrals"] < c["max_deferrals"]:
                L.write_file(next_path, str(time.time()))
                return wake(session, "deferred", DEFERRED_MSG.format(r=c["retry_minutes"], hm=now.strftime("%H:%M")), ctx)
            L.take_lock(project, session, c["lock_stale_minutes"], force=True)
        msg = savepoint_msg(now, int(round(delay)), L.target(data, project), ctx, c, minimum)
        return wake(session, "savepoint", msg, ctx)
    if a["ticks_done"] >= c["ticks"]:
        L.log(session, SCRIPT, "exit", "done", ctx)
        return 0
    if not L.in_work_hours(now, c["work_hours"]):
        L.log(session, SCRIPT, "exit", "outside work hours", ctx)
        return 0
    k = a["ticks_done"] + 1
    return wake(session, "tick", TICK_MSG.format(k=k, m=c["ticks"], line=tick_line(now, k, ctx, c, minimum)), ctx)


def main():
    try:
        data = L.read_input()
        conf = L.load_conf()
        if data is None or conf is None or L.is_subagent(data):
            return 0
        session = L.session_of(data)
        if not session:
            return 0
        event = data.get("hook_event_name")
        if event == "UserPromptSubmit":
            return prompt_submit(data, session, conf)
        if event != "Stop" or not conf["idle_timer"]["enabled"]:
            return 0
        project = L.project_of(data, conf)
        if not project:
            return 0
        ep = L.entrypoint(data.get("transcript_path") or "")
        if ep is not None and ep in conf["idle_timer"]["skip_entrypoints"]:
            L.log(session, SCRIPT, "skip", f"entrypoint {ep}")
            return 0
        return stop(data, session, project, conf["idle_timer"])
    except Exception:
        return 0


if __name__ == "__main__":
    sys.exit(main())
