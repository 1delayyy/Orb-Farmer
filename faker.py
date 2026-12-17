"""Fake game process creation: base executable, placement, launch, state, cleanup.

Discord's quest detection only reads the *process list* — it looks for a
process whose name matches the game's expected executable (e.g.
``overwatch.exe``). There is no verification of what the file actually is.

So we copy a base executable and rename it. To stay anti-virus friendly the
base is, in order of preference:

  1. cmd      — a copy of C:\\Windows\\System32\\cmd.exe, kept alive by an
                infinite ``ping -t`` loop. Microsoft-signed, hash known to
                every AV, no extra files needed.  (default)
  2. pythonw  — a copy of the local pythonw.exe plus pythonXX.dll next to it,
                idling via ``-c time.sleep(...)``. Also a known signed hash.
  3. compile  — a ~2 KB C# sleeper built with the .NET Framework csc.exe that
                ships with Windows. Fresh hash each build: some AVs flag it
                once, so this is only a fallback (config ``base_exe``).
  4. notepad  — last resort.

Whichever kind is used, the launched process shows up under the game's name
and can be killed with taskkill /T.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from util import GAMES, FARMED, STATE_FILE, log, pid_alive, read_json, sanitize_segment, slugify, write_json

CSHARP_SLEEPER = "using System.Threading; class P { static void Main() { Thread.Sleep(Timeout.Infinite); } }"

CSC_CANDIDATES = (
    r"C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe",
    r"C:\Windows\Microsoft.NET\Framework\v4.0.30319\csc.exe",
)

BASE_DIR = FARMED / "base"
BASE_EXE = BASE_DIR / "sleeper.exe"

# creationflags: DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW
_LAUNCH_FLAGS = 0x00000008 | 0x00000200 | 0x08000000

# pythonw idles for ~31 years without touching stdin
_PYTHONW_IDLE = "import time; time.sleep(1_000_000_000)"


def _system_root():
    return Path(os.environ.get("SystemRoot", r"C:\Windows"))


def _find_csc():
    for cand in CSC_CANDIDATES:
        if Path(cand).exists():
            return cand
    return shutil.which("csc")


def _cmd_base():
    p = _system_root() / "System32" / "cmd.exe"
    return p if p.exists() else None


def _notepad_base():
    p = _system_root() / "System32" / "notepad.exe"
    return p if p.exists() else None


def _pythonw_base():
    """Local pythonw.exe + the DLLs it needs beside a renamed copy."""
    d = Path(sys.executable).parent
    pw = d / "pythonw.exe"
    if not pw.exists():
        return None
    dlls = sorted(d.glob("python3*.dll"))
    if not dlls:
        return None
    extras = []
    for name in ("vcruntime140.dll", "vcruntime140_1.dll"):
        if (d / name).exists():
            extras.append(d / name)
    return {"dir": d, "pythonw": pw, "dlls": dlls + extras}


def resolve_base(preference="auto"):
    """Return (kind, base) honouring the configured preference."""
    order = ("cmd", "pythonw", "compile", "notepad")
    if preference and preference != "auto":
        order = (preference,) + tuple(k for k in ("cmd", "pythonw", "compile", "notepad") if k != preference)
    for kind in order:
        if kind == "cmd":
            base = _cmd_base()
            if base:
                return kind, base
        elif kind == "pythonw":
            base = _pythonw_base()
            if base:
                return kind, base
        elif kind == "compile":
            base = _find_csc()
            if base:
                return kind, base
        elif kind == "notepad":
            base = _notepad_base()
            if base:
                return kind, base
    raise RuntimeError("no base executable available (cmd.exe / pythonw / csc / notepad all missing)")


def _compile_sleeper():
    """Build the csc fallback exe once, cached in farmed/base/."""
    if BASE_EXE.exists() and BASE_EXE.stat().st_size > 0:
        return BASE_EXE
    BASE_DIR.mkdir(parents=True, exist_ok=True)
    csc = _find_csc()
    if not csc:
        raise RuntimeError("csc.exe not found")
    src = BASE_DIR / "sleeper.cs"
    src.write_text(CSHARP_SLEEPER, encoding="utf-8")
    proc = subprocess.run(
        [csc, "/nologo", "/target:winexe", f"/out:{BASE_EXE}", str(src)],
        capture_output=True,
        timeout=90,
    )
    if not (BASE_EXE.exists() and proc.returncode == 0):
        raise RuntimeError(f"csc failed: {proc.stderr.decode('utf-8', 'replace')[:200]}")
    log("compiled base sleeper exe with csc (AV may ask about it once)", "warn")
    return BASE_EXE


def _fake_target(game_name, exe_rel, folder=None):
    """Plain-mode target: farmed/games/<slug>/<ExeName>.exe"""
    slug = sanitize_segment(folder) if folder else slugify(game_name)
    leaf = sanitize_segment(os.path.basename(exe_rel.replace("/", os.sep)))
    if not leaf.lower().endswith(".exe"):
        leaf += ".exe"
    target = GAMES / slug / leaf
    target.parent.mkdir(parents=True, exist_ok=True)
    return target


def _write_manifest_safe(steam_info, root):
    from steam_mode import write_appmanifest

    return write_appmanifest(
        steam_info["appid"],
        steam_info["name"],
        steam_info["installdir"],
        root,
        depot_id=steam_info.get("depot_id"),
    )


def make_fake(game_name, exe_name, mode="plain", steam_root=None, steam_info=None, preference="auto", folder=None):
    """Create the fake executable (and Steam manifest when mode=='steam').

    Returns a record dict:
        {game, mode, base_kind, exe_path, acf_path|None, created:[...], env|None}
    Files that already existed are launched but NOT recorded for deletion.
    """
    kind, base = resolve_base(preference)
    record = {
        "game": game_name,
        "mode": mode,
        "base_kind": kind,
        "exe_path": None,
        "acf_path": None,
        "created": [],
        "env": None,
        "appid": (steam_info or {}).get("appid"),
    }

    if mode == "steam" and steam_root and steam_info:
        root = Path(steam_root)
        acf, acf_created = _write_manifest_safe(steam_info, root)
        record["acf_path"] = str(acf)
        if acf_created:
            record["created"].append(str(acf))
        rel = steam_info["executable"]
        installdir = sanitize_segment(steam_info.get("installdir") or "")
        rel_parts = [sanitize_segment(p) for p in rel.split("/") if p.strip()]
        # steamcmd launch paths are relative to the install folder; don't double it up
        if rel_parts and rel_parts[0].lower() == installdir.lower():
            rel_parts = rel_parts[1:]
        exe_path = root / "steamapps" / "common" / Path(*([installdir] + rel_parts))
        exe_path.parent.mkdir(parents=True, exist_ok=True)
        if exe_path.exists():
            log(f"{exe_path.name} already exists in the Steam folder — using it as-is", "warn")
        else:
            _place_base(kind, base, exe_path, record)
            record["created"].append(str(exe_path))
        record["exe_path"] = str(exe_path)
        record["exes"] = [str(exe_path)]
        return record

    exe_path = _fake_target(game_name, exe_name, folder=folder)
    if exe_path.exists():
        os.unlink(exe_path)
    _place_base(kind, base, exe_path, record)
    record["created"].append(str(exe_path))
    record["exe_path"] = str(exe_path)
    return record


def _place_base(kind, base, exe_path, record):
    """Copy the base executable to exe_path, plus companion files for pythonw."""
    if kind == "pythonw":
        shutil.copy2(base["pythonw"], exe_path)
        for dll in base["dlls"]:
            dest = exe_path.parent / dll.name
            if not dest.exists():
                shutil.copy2(dll, dest)
                record["created"].append(str(dest))
        record["env"] = {
            "PYTHONHOME": str(base["dir"]),
            "PYTHONNOUSERSITE": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        return
    if kind == "compile":
        base = _compile_sleeper()
    shutil.copy2(base, exe_path)


def launch(exe_path, base_kind="cmd", env=None):
    """Start the fake game detached; returns its pid."""
    full_env = None
    if env:
        full_env = dict(os.environ)
        full_env.update(env)
    if base_kind == "cmd":
        # Single command-line string on purpose: keeps `cmd /k ping ... >nul`
        # free of the /k quote-stripping rules that break list-quoted args.
        cmdline = f'"{exe_path}" /k ping -t 127.0.0.1 >nul'
        proc = subprocess.Popen(cmdline, creationflags=_LAUNCH_FLAGS, env=full_env)
    else:
        args = [str(exe_path)]
        if base_kind == "pythonw":
            args += ["-c", _PYTHONW_IDLE]
        proc = subprocess.Popen(args, creationflags=_LAUNCH_FLAGS, env=full_env)
    return proc.pid


def stop_pid(pid):
    if not pid:
        return
    try:
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, timeout=15)
    except Exception:
        pass


def _prune_dirs(path, stop_roots):
    """Remove empty parent directories of `path`, stopping at stop_roots."""
    stops = set()
    for r in stop_roots:
        if not r:
            continue
        try:
            stops.add(str(Path(r).resolve()))
        except Exception:
            stops.add(str(r))
    cur = Path(path).parent
    while True:
        try:
            resolved = str(cur.resolve())
        except Exception:
            return
        if resolved in stops:
            return
        try:
            if any(cur.iterdir()):
                return
            cur.rmdir()
        except Exception:
            return
        cur = cur.parent


def _any_alive(rec):
    pids = rec.get("pids") or [rec.get("pid")]
    return any(pid_alive(p) for p in pids if p)


def cleanup_record(record, kill=True):
    """Stop the fake process and delete files we created."""
    if record.get("mode") == "epic":
        import epic_mode

        epic_mode.stop(record, kill=kill)
        return
    if kill and record.get("pid") and pid_alive(record["pid"]):
        stop_pid(record["pid"])
    stop_roots = [GAMES]
    if record.get("acf_path"):
        steamapps = Path(record["acf_path"]).parent
        stop_roots.append(steamapps / "common")
        stop_roots.append(steamapps)
    for p in record.get("created") or []:
        try:
            os.unlink(p)
        except FileNotFoundError:
            pass
        except Exception as e:
            log(f"could not delete {p}: {e}", "warn")
    for p in record.get("created") or []:
        _prune_dirs(p, stop_roots)


# ── persistent state (survives crashes; `clean` sweeps orphans) ──────────────

def load_state():
    state = read_json(STATE_FILE) or {}
    state.setdefault("items", [])
    state.setdefault("history", [])
    return state


def save_state(state):
    write_json(STATE_FILE, state)


def add_item(state, record):
    record["started"] = time.time()
    state["items"].append(record)
    save_state(state)


def remove_item(state, record):
    if record in state["items"]:
        state["items"].remove(record)
    state["history"].append(
        {k: record.get(k) for k in ("game", "exe_path", "acf_path", "mode", "pid", "started", "quest_id")}
    )
    state["history"] = state["history"][-50:]
    save_state(state)


def running_items(state=None):
    state = state or load_state()
    return [r for r in state["items"] if _any_alive(r)]


def sweep(state=None):
    """Clean up records whose process is gone. Returns number of items swept."""
    state = state if state is not None else load_state()
    swept = 0
    for rec in list(state["items"]):
        if not _any_alive(rec):
            cleanup_record(rec, kill=False)
            remove_item(state, rec)
            swept += 1
    save_state(state)
    return swept