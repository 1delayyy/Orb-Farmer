"""Serial quest relay with a live session controller.

    python relay.py              # queue from the live tab, beat them serially
    python relay.py --preview    # print the queue without beating
    questfarmer.py pick --now    # same controller over a picked menu

One quest at a time, verified: seeds each quest, checks the % genuinely
climbs over 3 beats, rides to completion, notes the in-app claim, then moves
to the next. The heartbeat route counts real elapsed time 1:1 with wall time
while the session is alive; a terminal beat closes it (ring freezes at once).

While a session runs, commands arrive from two fronts (see control.py):
typed lines in this terminal, or `questfarmer.py ctl …` from any window.
    s=stop (freeze, park)   p=pause (hold beats, no freeze)   r=resume
    n=next/skip             <number|id|name>=switch (side trip, then return)
    st=status   l=list   q=quit   h=help
Progress is banked server-side on every stop, so parked quests resume from
where they stopped.
"""
from __future__ import annotations

import queue as tq
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from discord_api import DiscordAPI, DiscordError
from util import log, set_token_mask

TARGET = 900.0        # play-quest standard: 15 minutes of desktop play
BEAT_EVERY = 30.0     # client-like cadence
VIDEO_BEAT_EVERY = 8.0
VERIFY_AFTER = 3      # beats before the climb check (~90 s)
CHUNK = 2.0           # command-poll granularity inside sleeps

# (quest id, label, Discord application id or None, kind, target seconds)
# ids/names from tonight's sweeps; app ids confirmed by live heartbeats.
# Offline fallback — the live tab is the real source.
QUEUE = [
    ("1557221926944899082", "Petit Planet Official Launch", "1555078804370890823", "play", 900.0),
    ("1579409057880735795", "ANIIMO SEASON 2", "1468082130474111047", "play", 900.0),
    ("1560192198614458419", "Anniversary | Claim over $150 in rewards", "1437509662303059998", "play", 900.0),
    ("1572687341787553893", "EXODUS Demo", "1579636392680751104", "play", 900.0),
    ("1572739144407457895", "STALZONE", "1124351909235539978", "play", 900.0),
    ("1575505398306185350", "Zenless Zone Zero Ver.3.4", None, "play", 900.0),
    ("1573024454643294419", "Capcom Holiday", None, "play", 900.0),
]

_APP_CACHE = {}


def resolve_app_ids(api, need):
    """One list_quests fills every missing application id (scarce route)."""
    try:
        data = api.list_quests()
    except DiscordError as e:
        log(f"relay: app-id lookup failed: {e}", "warn")
        return {}
    from quests import parse_quest_list

    views, _ = parse_quest_list(data)
    _APP_CACHE.update({v["id"]: str(v["app_id"]) for v in views if v["id"] in need})
    return _APP_CACHE


def _nap(total, hook):
    """Sleep in small chunks, polling the command hook. Returns an action or None."""
    end = time.time() + total
    while time.time() < end:
        if hook is not None:
            action = hook()
            if action:
                return action
        time.sleep(min(CHUNK, max(0.05, end - time.time())))
    if hook is not None:
        action = hook()
        if action:
            return action
    return None


def _close_session(api, qid, app_id, action, label, value):
    """Terminal beat unless pausing warm; returns the driver-facing status."""
    if action == "pause":
        log(f"relay: '{label}' paused — beats held at {(value or 0):.0f}s (resume: r)", "dim")
        return "paused"
    log(f"relay: '{label}' — '{action}' received, closing the session (terminal beat)", "dim")
    try:
        api.heartbeat(qid, app_id, terminal=True)
    except DiscordError:
        pass
    return {
        "stop": "stopped",
        "next": "skipped",
        "skip": "skipped",
        "switch": "switched",
        "quit": "quit",
    }.get(action, "stopped")


def run_quest(api, qid, app_id, label, target=None, hook=None, info=None):
    """Beat one play quest. Status: complete|flat|error|stopped|paused|skipped|switched|quit."""
    tgt = float(target or TARGET)
    seed = None
    beats = 0
    verified = False
    last_report = 0.0
    action = None
    try:
        while True:
            if hook is not None:
                action = hook()
                if action:
                    break
            try:
                r = api.heartbeat(qid, app_id, terminal=False)
            except DiscordError as e:
                if e.status in (400, 403, 404, 409, 410):
                    log(f"relay: '{label}' unavailable: {e}", "warn")
                    return "error"
                log(f"relay: '{label}' beat bounced ({e.status}) — retrying", "warn")
                action = _nap(45, hook)
                if action:
                    break
                continue
            beats += 1
            prog = (r.get("progress") or {}).get("PLAY_ON_DESKTOP") or {}
            value = float(prog.get("value") or 0)
            if info is not None:
                info["value"] = value
                info["label"] = label
            if seed is None:
                seed = value
                log(f"relay: '{label}' seeded at {value:.0f}s / {tgt:.0f}s", "info")
            if r.get("completed_at") or value >= tgt:
                try:
                    api.heartbeat(qid, app_id, terminal=True)
                except DiscordError:
                    pass
                log(f"relay: '{label}' COMPLETE — press Claim Reward in Discord", "ok")
                return "complete"
            if not verified and beats >= VERIFY_AFTER:
                verified = True
                if value <= seed + 30:
                    log(f"relay: '{label}' NOT climbing ({seed:.0f}s -> {value:.0f}s) — moving on", "warn")
                    return "flat"
                log(f"relay: '{label}' climbing OK ({seed:.0f}s -> {value:.0f}s over {beats} beats)", "ok")
            if time.time() - last_report >= 120:
                last_report = time.time()
                log(
                    f"relay: '{label}' {value / tgt * 100:5.1f}%  "
                    f"{value:.0f}s/{tgt:.0f}s  left {(tgt - value) / 60:.1f}m",
                    "info",
                )
            action = _nap(BEAT_EVERY, hook)
            if action:
                break
    except KeyboardInterrupt:
        action = "quit"
    if action:
        return _close_session(api, qid, app_id, action, label, seed)
    return "error"


def run_video_quest(api, qid, label, target, hook=None, info=None):
    """Watch-time lane: video-progress beats every ~8 s with real-time stamps."""
    tgt = float(target or 120)
    started = time.time()
    seeded = 0.0
    last_report = 0.0
    grace_end = None
    action = None
    try:
        while True:
            cur = seeded + (time.time() - started)
            if hook is not None:
                action = hook()
                if action:
                    break
            try:
                r = api.video_progress(qid, min(tgt, cur))
            except DiscordError as e:
                if e.status in (400, 403, 404, 409, 410):
                    log(f"relay: '{label}' unavailable: {e}", "warn")
                    return "error"
                log(f"relay: '{label}' beat bounced ({e.status}) — retrying", "warn")
                action = _nap(45, hook)
                if action:
                    break
                continue
            if info is not None:
                info["value"] = min(cur, tgt)
                info["label"] = label
            prog = ((r.get("progress") or {}).get("WATCH_VIDEO") or {}).get("value")
            try:
                prog = float(prog) if prog is not None else None
            except (TypeError, ValueError):
                prog = None
            if prog is not None and prog > cur:
                seeded, started, cur = prog, time.time(), prog
            if r.get("completed_at"):
                log(f"relay: '{label}' COMPLETE — press Claim Reward in Discord", "ok")
                return "complete"
            if cur >= tgt:
                if grace_end is None:
                    grace_end = time.time() + 60  # give the server a minute to confirm
                elif time.time() >= grace_end:
                    log(f"relay: '{label}' reached the {tgt:.0f}s target — COMPLETE", "ok")
                    return "complete"
            if time.time() - last_report >= 30:
                last_report = time.time()
                shown = min(cur, tgt)
                log(f"relay: '{label}' {shown / tgt * 100:5.1f}%  {shown:.0f}s/{tgt:.0f}s", "info")
            action = _nap(VIDEO_BEAT_EVERY, hook)
            if action:
                break
    except KeyboardInterrupt:
        action = "quit"
    if action:
        if action == "pause":
            log(f"relay: '{label}' paused at {min(seeded + (time.time() - started), tgt):.0f}s", "dim")
            return "paused"
        log(f"relay: '{label}' — '{action}' received, watch time banked", "dim")
        return {"next": "skipped", "skip": "skipped", "switch": "switched", "quit": "quit"}.get(action, "stopped")
    return "error"


def _resolve(token, entries, targets):
    """Map '3' / an id / a name fragment to an entry index, or None."""
    t = (token or "").strip().lower()
    if not t:
        return None
    if t.isdigit():
        i = int(t) - 1
        if targets and 0 <= i < len(targets):
            qid = str(targets[i].get("id"))
            for j, e in enumerate(entries):
                if e[0] == qid:
                    return j
        if 0 <= i < len(entries):
            return i
        return None
    for j, e in enumerate(entries):
        if e[0] == t:
            return j
    for j, e in enumerate(entries):
        if t in str(e[1]).lower():
            return j
    return None


def run_serial(api, entries, targets=None, interactive=False):
    """Serial driver with the live control channel.

    entries:  [(qid, label, app_id, kind, target), ...]
    targets:  numbered menu rows (view dicts) for 'switch <n>' resolution
    interactive: also read command lines from stdin (same terminal)
    """
    import control as ctl

    entries = list(entries)
    # clear any command a previous (dead) session left un-acked
    raw = ctl.read_command()
    if raw:
        ctl.ack_command(raw[2], "stale-at-start")
    need = {e[0] for e in entries if e[3] != "video" and not e[2]}
    if need:
        resolve_app_ids(api, need)
        entries = [(e[0], e[1], e[2] or _APP_CACHE.get(e[0]), e[3], e[4]) for e in entries]

    lines = tq.Queue()
    if interactive:
        def _reader():
            while True:
                try:
                    line = input()
                except (EOFError, KeyboardInterrupt):
                    lines.put(None)
                    return
                lines.put(line)

        threading.Thread(target=_reader, daemon=True).start()
        print(ctl.HELP.strip())

    switch_box = {}
    info = {}
    idx = 0
    parked = False
    side = None
    cur = None
    running = True
    tally = {}
    log(f"relay: {len(entries)} quest(s) queued — serial, controllable (h = help)", "ok")

    def poll():
        if interactive:
            while True:
                try:
                    line = lines.get_nowait()
                except tq.Empty:
                    break
                if line is None:
                    continue
                parsed = ctl.parse_command(line)
                if parsed:
                    if parsed[0] == "switch":
                        switch_box["arg"] = parsed[1]
                    return parsed
        raw = ctl.read_command()
        if raw:
            cmd, arg, nonce = raw
            ctl.ack_command(nonce, cmd, arg)
            parsed = (cmd, arg)
            if cmd == "switch":
                switch_box["arg"] = arg
            return parsed
        return None

    def show_status():
        e = entries[idx] if 0 <= idx < len(entries) else None
        mode = "beating" if cur else ("parked" if parked else "idle")
        val = info.get("value")
        pct = f"{val / (e[4] or 1) * 100:5.1f}%" if (val is not None and e) else "    —  "
        print(f"  [{mode}] {e[1] if e else '—'}  {pct}  queue {min(idx + 1, len(entries))}/{len(entries)}")

    def show_list():
        for j, e in enumerate(entries):
            mark = ">" if j == idx else " "
            print(f"  {mark} {j + 1}) {e[1][:44]:<44} {e[3]} {e[4]:.0f}s")

    def hook():
        ctl.write_status(
            "beating" if cur else "idle",
            quest=(cur or (entries[idx] if 0 <= idx < len(entries) else (None, "—")))[1],
            value=info.get("value"),
            target=(cur or (entries[idx] if 0 <= idx < len(entries) else (None, None, None, None, 1)))[4],
            queue=[e[1] for e in entries],
            idx=idx,
        )
        got = poll()
        if got is None:
            return None
        cmd = got[0]
        if cmd in ("status", "list", "help"):
            {"status": show_status, "list": show_list, "help": lambda: print(ctl.HELP.strip())}[cmd]()
            return None
        if cmd == "switch":
            return "switch"
        return cmd

    while running:
        if cur is None and not parked:
            if side is not None:
                idx, side, parked = side, None, True  # side trip over → return to the parked quest
            elif idx < len(entries):
                cur = entries[idx]
            elif interactive:
                pass  # queue exhausted — fall through to the idle loop
            else:
                break
        if cur is None:
            ctl.write_status("idle", queue=[e[1] for e in entries], idx=idx)
            got = poll()
            if got is None:
                if not interactive:
                    break
                time.sleep(0.5)
                continue
            cmd, arg = got
            if cmd == "quit":
                running = False
            elif cmd == "status":
                show_status()
            elif cmd == "list":
                show_list()
            elif cmd == "help":
                print(ctl.HELP.strip())
            elif cmd == "switch":
                t = _resolve(arg, entries, targets)
                if t is None:
                    log(f"relay: cannot match '{arg}' to a queued quest", "warn")
                else:
                    cur, parked = entries[t], False
            elif cmd == "resume":
                if 0 <= idx < len(entries):
                    cur, parked = entries[idx], False
                else:
                    log("relay: nothing parked to resume", "dim")
            elif cmd == "next":
                if parked:
                    parked, idx = False, idx + 1
                else:
                    log("relay: nothing parked — n starts/skips a running session", "dim")
            elif cmd in ("stop", "pause"):
                log(f"relay: already parked at {entries[idx][1] if 0 <= idx < len(entries) else '—'} (r = resume, n = next)", "dim")
            else:
                log(f"relay: idle — '{cmd}' does nothing here (h = help)", "dim")
            continue

        e = cur
        if e[3] == "play" and not e[2]:
            log(f"relay: '{e[1]}' has no application id — skipping", "warn")
            tally["error"] = tally.get("error", 0) + 1
            cur = None
            idx += 1
            continue
        log(f"relay: -- next up: '{e[1]}' ({e[3]})", "info")
        info.clear()
        status = (
            run_video_quest(api, e[0], e[1], e[4], hook=hook, info=info)
            if e[3] == "video"
            else run_quest(api, e[0], e[2], e[1], target=e[4], hook=hook, info=info)
        )
        cur = None

        if status == "switched":
            t = _resolve(switch_box.get("arg", ""), entries, targets)
            if t is None:
                log(f"relay: switch target '{switch_box.get('arg', '')}' not found — resuming", "warn")
                cur = entries[idx] if 0 <= idx < len(entries) else None
                parked = cur is None
            else:
                if side is None:
                    side = idx
                idx, parked = t, False
                cur = entries[t]
            continue

        tally[status] = tally.get(status, 0) + 1
        if status == "quit":
            running = False
        elif side is not None:
            idx, side, parked = side, None, True
        elif status in ("stopped", "paused"):
            parked = True
        else:  # complete / flat / error / skipped
            idx += 1

    ctl.write_status("done", queue=[e[1] for e in entries], idx=idx)
    log(
        "relay: wrap — " + (", ".join(f"{k}={v}" for k, v in sorted(tally.items())) or "nothing run"),
        "ok",
    )


def _stale(view):
    ea = view.get("expires_at")
    if not ea:
        return False
    from datetime import datetime, timezone

    try:
        dt = datetime.fromisoformat(str(ea).replace("Z", "+00:00"))
    except ValueError:
        return False
    return dt < datetime.now(timezone.utc)


def queue_from_tab(api):
    """Live-tab queue: enrolled, unfinished, orb-paying play/video quests."""
    try:
        data = api.list_quests()
    except DiscordError as e:
        log(f"relay: tab lookup failed ({e}) — falling back to the built-in queue", "warn")
        return None
    from quests import parse_quest_list, is_complete

    views, _ = parse_quest_list(data)
    out = []
    for v in views:
        if (
            v["kind"] in ("play", "video")
            and v.get("orbs")
            and v.get("enrolled")
            and not is_complete(v)
            and not _stale(v)
        ):
            app = str(v["app_id"]) if v.get("app_id") else None
            out.append((v["id"], v["name"], app, v["kind"], float(v.get("target_sec") or 900)))
    return out


def main():
    tok = (Path(__file__).resolve().parent / "farmed" / "token.txt").read_text(encoding="utf-8").strip()
    set_token_mask(tok)
    api = DiscordAPI(tok, {})
    queue = queue_from_tab(api)
    if queue is None:
        log("relay: tab unavailable — using the built-in queue", "warn")
        queue = list(QUEUE)
    elif not queue:
        log("relay: nothing queued in the live tab — all caught up", "ok")
        return
    if "--preview" in sys.argv:
        for qid, label, app, kind, tgt in queue:
            print(f"{qid}  {label}  {kind} {tgt:.0f}s  app={app or '(resolve at turn)'}")
        print(f"preview: {len(queue)} quest(s) queued")
        return
    run_serial(api, queue)


if __name__ == "__main__":
    main()
