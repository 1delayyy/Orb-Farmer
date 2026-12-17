"""Live control channel for running farm sessions.

Two fronts write, one reader acts:
  - the same terminal: an interactive reader thread feeds typed lines in;
  - another window:   python questfarmer.py ctl stop|pause|resume|skip|quit|status|list|switch <t>

Both land in farmed/control.json; the session loop polls it between beat
chunks (~2 s), acks it, and keeps farmed/control_status.json fresh so
`ctl status` can report a live session from anywhere.
"""
from __future__ import annotations

import json
import os
import time

from util import FARMED

CONTROL_FILE = FARMED / "control.json"
STATUS_FILE = FARMED / "control_status.json"

HELP = (
    "session commands (type anytime, Enter to send):   "
    "s=stop  p=pause  r=resume  n=next/skip  <number|id|name>=switch  "
    "st=status  l=list  q=quit  h=help"
)


def send_command(cmd, arg=""):
    """Fire-and-forget from any window/process."""
    payload = {"cmd": cmd, "arg": arg, "nonce": time.time(), "ts": time.time()}
    tmp = CONTROL_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload), encoding="utf-8")
    os.replace(tmp, CONTROL_FILE)


def read_command():
    """Return (cmd, arg, nonce) if a fresh un-acked command is waiting, else None."""
    try:
        data = json.loads(CONTROL_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not data.get("cmd"):
        return None
    nonce = data.get("nonce")
    if data.get("acked") == nonce:
        return None
    if time.time() - float(data.get("ts") or 0) > 120:
        ack_command(nonce, "stale")
        return None
    return (str(data["cmd"]).lower(), str(data.get("arg") or ""), nonce)


def ack_command(nonce, cmd, arg=""):
    try:
        data = json.loads(CONTROL_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    if isinstance(data, dict) and data.get("nonce") == nonce:
        data["acked"] = nonce
        data["result"] = cmd
        try:
            CONTROL_FILE.write_text(json.dumps(data), encoding="utf-8")
        except OSError:
            pass


def write_status(state, quest=None, value=None, target=None, queue=None, idx=None):
    pct = (float(value) / float(target) * 100) if (value is not None and target) else None
    payload = {
        "state": state,  # beating | idle | paused
        "quest": quest,
        "value": value,
        "target": target,
        "pct": pct,
        "queue": queue,
        "idx": idx,
        "ts": time.time(),
    }
    try:
        tmp = STATUS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        os.replace(tmp, STATUS_FILE)
    except OSError:
        pass


def read_status(max_age=15.0):
    try:
        data = json.loads(STATUS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or time.time() - float(data.get("ts") or 0) > max_age:
        return None
    return data


def parse_command(line):
    """Map a typed line to (cmd, arg); None = nothing to do."""
    s = (line or "").strip().lower()
    if not s:
        return None
    head, _, rest = s.partition(" ")
    rest = rest.strip()
    if head in ("s", "stop", "halt"):
        return ("stop", "")
    if head in ("p", "pause"):
        return ("pause", "")
    if head in ("r", "resume", "go"):
        return ("resume", "")
    if head in ("n", "next", "skip", "k"):
        return ("next", "")
    if head in ("q", "quit", "x", "exit"):
        return ("quit", "")
    if head in ("st", "status"):
        return ("status", "")
    if head in ("l", "list"):
        return ("list", "")
    if head in ("h", "help", "?"):
        return ("help", "")
    if head in ("sw", "switch"):
        return ("switch", rest)
    return ("switch", s)  # bare token: menu number, quest id, or name fragment
