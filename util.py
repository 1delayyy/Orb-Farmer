"""Shared helpers for Orb Farmer: console colours, logging, paths, input."""
from __future__ import annotations

import ctypes
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
FARMED = ROOT / "farmed"
CACHE = FARMED / "cache"
GAMES = FARMED / "games"
STATE_FILE = FARMED / "state.json"
LOG_FILE = FARMED / "farmer.log"

_TOKEN_MASK = {"value": None}


def ensure_dirs():
    for d in (FARMED, CACHE, GAMES):
        d.mkdir(parents=True, exist_ok=True)


def farmed(*parts) -> Path:
    """Path inside farmed/, creating parent dirs on the way."""
    p = FARMED.joinpath(*parts)
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


# ── colours / console ─────────────────────────────────────────────────────────

class C:
    RESET = "\x1b[0m"
    BOLD = "\x1b[1m"
    DIM = "\x1b[2m"
    RED = "\x1b[31m"
    GREEN = "\x1b[32m"
    YELLOW = "\x1b[33m"
    BLUE = "\x1b[34m"
    MAGENTA = "\x1b[35m"
    CYAN = "\x1b[36m"
    GRAY = "\x1b[90m"
    WHITE = "\x1b[97m"


def enable_vt():
    """Enable ANSI escape codes in the Windows console."""
    if os.name != "nt":
        return
    try:
        k32 = ctypes.windll.kernel32
        h = k32.GetStdHandle(-11)
        mode = ctypes.c_uint32()
        k32.GetConsoleMode(h, ctypes.byref(mode))
        k32.SetConsoleMode(h, mode.value | 0x0004)  # ENABLE_VIRTUAL_TERMINAL_PROCESSING
    except Exception:
        pass


def supports_color():
    if os.environ.get("NO_COLOR"):
        return False
    return bool(sys.stdout.isatty())


COLOR_ON = supports_color()


def paint(text, *styles):
    if not COLOR_ON or not styles:
        return text
    return "".join(styles) + text + C.RESET


def say(text="", *styles):
    print(paint(text, *styles), flush=True)


def log(msg, level="info"):
    stamp = time.strftime("%H:%M:%S")
    colors = {"info": C.CYAN, "ok": C.GREEN, "warn": C.YELLOW, "error": C.RED, "dim": C.GRAY}
    line = f"[{stamp}] {msg}"
    tok = _TOKEN_MASK["value"]
    if tok and tok in line:
        line = line.replace(tok, "<token>")
    print(paint(f"[{stamp}] ", C.GRAY) + paint(msg, colors.get(level, C.CYAN)), flush=True)
    try:
        ensure_dirs()
        with open(LOG_FILE, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except Exception:
        pass


def set_token_mask(tok):
    _TOKEN_MASK["value"] = tok or None


# ── text helpers ──────────────────────────────────────────────────────────────

def slugify(name, limit=60):
    s = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return (s or "game")[:limit]


def sanitize_segment(name):
    """Strip characters that are illegal in a single Windows path segment."""
    s = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", str(name)).strip(" .")
    return s or "untitled"


def human_dur(seconds):
    seconds = max(0, int(round(seconds)))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h{m:02d}m"
    return f"{m:02d}m{s:02d}s"


def bar(cur, total, width=26):
    total = max(1.0, float(total))
    frac = min(1.0, max(0.0, float(cur) / total))
    filled = int(round(frac * width))
    return "[" + "#" * filled + "." * (width - filled) + f"] {frac * 100:5.1f}%"


def pick_from_list(items, fmt, prompt="select"):
    """Numbered picker. Returns the chosen item or None (q/enter/0/EOF)."""
    for i, it in enumerate(items, 1):
        print(f"  {C.BOLD}{i:2d}.{C.RESET} {fmt(it)}" if COLOR_ON else f"  {i:2d}. {fmt(it)}")
    n = len(items)
    while True:
        try:
            raw = input(paint(f"  {prompt} [1-{n}] (q=back): ", C.CYAN) if COLOR_ON else f"  {prompt} [1-{n}] (q=back): ")
        except (EOFError, KeyboardInterrupt):
            print()
            return None
        raw = raw.strip()
        if raw.lower() in ("q", "quit", "0", ""):
            return None
        try:
            idx = int(raw)
        except ValueError:
            continue
        if 1 <= idx <= n:
            return items[idx - 1]


def hidden_input(prompt):
    """Read a line without echoing (Windows: msvcrt)."""
    print(prompt, end="", flush=True)
    if os.name == "nt":
        import msvcrt

        buf = []
        while True:
            ch = msvcrt.getwch()
            if ch in ("\r", "\n"):
                print()
                break
            if ch == "\x03":
                raise KeyboardInterrupt
            if ch == "\x08":
                if buf:
                    buf.pop()
                    print("\b \b", end="", flush=True)
            elif ch == "\x00":
                msvcrt.getwch()  # swallow arrow-key second byte
            else:
                buf.append(ch)
                print("*", end="", flush=True)
        return "".join(buf)
    return input()


def pid_alive(pid):
    if not pid:
        return False
    if os.name == "nt":
        try:
            k32 = ctypes.windll.kernel32
            h = k32.OpenProcess(0x1000, False, int(pid))  # QUERY_LIMITED_INFORMATION
            if not h:
                return False
            k32.CloseHandle(h)
            return True
        except Exception:
            return False
    try:
        os.kill(int(pid), 0)
        return True
    except Exception:
        return False


# ── files ─────────────────────────────────────────────────────────────────────

def read_json(path, default=None):
    try:
        with open(Path(path), "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return default


def write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
    os.replace(tmp, path)


# ── plain HTTP (no Discord headers) ───────────────────────────────────────────

def http_get_json(url, params=None, timeout=20, attempts=3):
    if params:
        url = url + "?" + urllib.parse.urlencode(params)
    last = None
    for attempt in range(attempts):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (OrbFarmer)", "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                return json.loads(raw.decode("utf-8")) if raw else {}
        except Exception as e:
            last = e
            time.sleep(1 + attempt)
    if last:
        raise last
    raise RuntimeError("request failed")