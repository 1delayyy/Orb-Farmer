"""Keep a fake game process alive for a window of time.

Optional helper: `python watchdog.py [minutes]`. The fake usually does not
need it (a process launched from a finished foreground command survives on its
own), but this re-launches it if anything ever takes it down.

Process lookup uses the Win32 toolhelp snapshot directly — tasklist argument
passing proved unreliable inside background shell jobs.
"""
from __future__ import annotations

import ctypes
import sys
import time
from ctypes import wintypes
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import faker
from util import log

GAME = "Fortnite"
EXE = "FortniteClient-Win64-Shipping.exe"
FOLDER = "Fortnite"  # exact verified path tail: Fortnite\FortniteClient-Win64-Shipping.exe
NAME_PREFIX = "fortniteclient-win64"

TH32CS_SNAPPROCESS = 0x00000002


class PROCESSENTRY32(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", ctypes.c_char * 260),
    ]


def _process_names():
    """Base image names of all processes, lowercased (toolhelp snapshot)."""
    k32 = ctypes.windll.kernel32
    snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snap or snap == -1:
        return []
    names = []
    try:
        entry = PROCESSENTRY32()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32)
        ok = k32.Process32First(snap, ctypes.byref(entry))
        while ok:
            names.append(entry.szExeFile.decode("utf-8", "replace").lower())
            ok = k32.Process32Next(snap, ctypes.byref(entry))
    finally:
        k32.CloseHandle(snap)
    return names


def _alive():
    return any(n.startswith(NAME_PREFIX) for n in _process_names())


def main():
    minutes = float(sys.argv[1]) if len(sys.argv) > 1 else 16.0
    end = time.time() + minutes * 60
    relaunches = 0
    log(f"watchdog up: keeping '{GAME}' alive for {minutes:.0f} min", "dim")
    while time.time() < end:
        if relaunches < 6 and not _alive():
            relaunches += 1
            exe_path = Path(faker.GAMES) / FOLDER / EXE
            if not exe_path.exists():
                rec = faker.make_fake(GAME, EXE, "plain", preference="cmd", folder=FOLDER)
                exe_path = Path(rec["exe_path"])
            pid = faker.launch(str(exe_path), "cmd")
            log(f"watchdog: fake was gone — relaunched pid {pid} (#{relaunches})", "warn")
        time.sleep(10)
    log("watchdog: window over, standing down", "dim")


if __name__ == "__main__":
    main()