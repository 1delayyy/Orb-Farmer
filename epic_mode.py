"""Epic Games Store install emulation (Fortnite-class quests).

Discord's newer detection consults the distribution-platform manifest before
believing a process: Steam games get the appmanifest_*.acf treatment (see
steam_mode / faker), Epic games the equivalent here — Epic's
``LauncherInstalled.dat`` under ``C:\\ProgramData\\Epic\\UnrealEngineLauncher``.

A real Fortnite install looks like::

    <Epic library root>\\Fortnite\\
        FortniteClient-Win64-Shipping.exe            (shallow variant)
        FortniteGame\\Binaries\\Win64\\
            FortniteClient-Win64-Shipping.exe        (real depth)

plus an entry in LauncherInstalled.dat keyed by AppName with the game's
catalog ids. This module fakes exactly that: library folder, executables at
the expected depths, manifest entry — and undoes all of it on cleanup.

    python epic_mode.py            # stage + launch Fortnite (manual use)
    python epic_mode.py cleanup    # remove it again
"""
from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import faker
from util import log, sanitize_segment

DAT = Path(r"C:\ProgramData\Epic\UnrealEngineLauncher\LauncherInstalled.dat")
BACKUP = faker.FARMED / "backup" / "LauncherInstalled.dat.orig"
DEFAULT_ROOTS = (Path(r"D:\Epic Games"), Path(r"C:\Epic Games"))

# Public catalog ids for Epic quest games we know about.
IDS_TABLE = {
    "fortnite": {
        "folder": "Fortnite",
        "ids": {
            "NamespaceId": "fn",
            "ItemId": "4fe75bbc5a674f4f9b356b5c90567da5",
            "ArtifactId": "Fortnite",
            "AppVersion": "++Fortnite+Release-35.10-CL-00000000-Windows",
        },
        "exe_rels": (
            "FortniteClient-Win64-Shipping.exe",
            r"FortniteGame\Binaries\Win64\FortniteClient-Win64-Shipping.exe",
        ),
    },
}


def _read_dat():
    try:
        with open(DAT, encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            data.setdefault("InstallationList", [])
            return data
    except Exception:
        pass
    return {"InstallationList": []}


def _write_dat(data):
    with open(DAT, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent="\t")


def _library_root(preferred=None):
    if preferred:
        return Path(preferred)
    for cand in DEFAULT_ROOTS:
        if cand.exists():
            return cand
    return DEFAULT_ROOTS[0]


def _base_exe():
    kind, base = faker.resolve_base("cmd")
    if kind == "cmd":
        return Path(base)
    kind, base = faker.resolve_base("auto")
    if kind == "compile":
        return Path(faker._compile_sleeper())
    return Path(base)


def prepare(game_name, exe_leaf=None, root=None):
    """Stage the fake Epic install. Returns a state record (not launched yet)."""
    info = IDS_TABLE.get(str(game_name).lower())
    folder = info["folder"] if info else sanitize_segment(game_name)
    install = _library_root(root) / folder
    exe_rels = tuple(info["exe_rels"]) if info else ((exe_leaf or f"{folder}.exe"),)

    created = []
    base = _base_exe()
    for rel in exe_rels:
        p = install / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        if not p.exists():
            shutil.copy2(base, p)
            created.append(str(p))

    patched = False
    if DAT.exists() and not BACKUP.exists():
        BACKUP.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(DAT, BACKUP)
    data = _read_dat()
    if not any(str(e.get("AppName", "")).lower() == str(game_name).lower() for e in data["InstallationList"]):
        ids = dict(info["ids"]) if info else {
            "NamespaceId": "",
            "ItemId": "",
            "ArtifactId": folder,
            "AppVersion": "0",
        }
        entry = {"InstallLocation": str(install)}
        entry.update(ids)
        entry["AppName"] = game_name
        data["InstallationList"].append(entry)
        patched = True
    if patched:
        _write_dat(data)

    return {
        "game": game_name,
        "mode": "epic",
        "root": str(install),
        "library": str(_library_root(root)),
        "exes": [str(install / rel) for rel in exe_rels],
        "created": created,
        "patched": patched,
        "pids": [],
    }


def start(rec):
    """Launch every staged executable. Returns the pids."""
    pids = []
    for path in rec.get("exes") or []:
        p = Path(path)
        if p.exists():
            pids.append(faker.launch(str(p), "cmd"))
    rec["pids"] = pids
    return pids


def _rmdir_tree_if_empty(cur, lib):
    """Post-order: empty child dirs first, then remove empty parents up to lib."""
    if not cur or not cur.exists() or str(cur) == lib:
        return
    try:
        for child in list(cur.iterdir()):
            if child.is_dir():
                _rmdir_tree_if_empty(child, lib)
        if any(cur.iterdir()):
            return
        cur.rmdir()
    except Exception:
        pass


def stop(rec, kill=True):
    """Kill the fakes, delete staged files, drop the manifest entry."""
    if kill:
        for pid in rec.get("pids") or []:
            if faker.pid_alive(pid):
                faker.stop_pid(pid)
    for p in rec.get("created") or []:
        try:
            Path(p).unlink()
        except FileNotFoundError:
            pass
        except Exception as e:
            log(f"could not delete {p}: {e}", "warn")
    # prune the install folder tree (and empty parents) up to the library root
    lib = str(rec.get("library") or "")
    _rmdir_tree_if_empty(Path(rec.get("root") or ""), lib)
    data = _read_dat()
    before = len(data["InstallationList"])
    data["InstallationList"] = [
        e for e in data["InstallationList"] if str(e.get("AppName", "")).lower() != str(rec.get("game", "")).lower()
    ]
    if len(data["InstallationList"]) != before:
        _write_dat(data)


def main():
    action = sys.argv[1] if len(sys.argv) > 1 else "stage"
    state = faker.load_state()
    rec = next((r for r in state["items"] if r.get("mode") == "epic"), None)
    if action == "cleanup":
        if rec is None:
            log("no epic fake in state", "dim")
            return
        stop(rec)
        state["items"].remove(rec)
        faker.save_state(state)
        log("epic install cleaned", "ok")
        return
    if action == "launch" and rec is not None:
        pids = start(rec)
        faker.save_state(state)
        for pid in pids:
            log(f"epic fake running: pid {pid}", "ok")
        return
    rec = prepare("Fortnite")
    pids = start(rec)
    state["items"] = [r for r in state["items"] if r.get("mode") != "epic"]
    state["items"].append(rec)
    faker.save_state(state)
    for pid in pids:
        log(f"epic fake running: pid {pid}", "ok")


if __name__ == "__main__":
    main()