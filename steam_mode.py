"""Steam helpers: install path + user id from the registry, store search,
steamcmd app metadata, and realistic appmanifest generation.

Some (newer) Discord quests verify that Steam has "the game" registered:
Discord reads  <steam>/steamapps/appmanifest_<appid>.acf  and expects the
executable under  <steam>/steamapps/common/<installdir>/.  We generate a
manifest that looks exactly like the one Steam writes when a download is in
progress (StateFlags 1026, real SteamID, staged depot), so the check passes
without downloading anything.
"""
from __future__ import annotations

import os
import time
from pathlib import Path

from util import http_get_json, log, sanitize_segment

STORE_SEARCH = "https://store.steampowered.com/api/storesearch"
STEAMCMD_INFO = "https://api.steamcmd.net/v1/info"


def steam_path(config=None):
    """Locate the Steam installation (registry override > config > defaults)."""
    if config and config.get("steam_path"):
        p = Path(config["steam_path"])
        if (p / "steam.exe").exists():
            return p
        log(f"configured steam_path {p} has no steam.exe — ignoring", "warn")
    if os.name == "nt":
        try:
            import winreg

            key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam")
            val, _ = winreg.QueryValueEx(key, "SteamPath")
            winreg.CloseKey(key)
            p = Path(val)
            if p.exists():
                return p
        except Exception:
            pass
    for cand in (
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Steam",
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Steam",
        Path("C:/Steam"),
    ):
        if (cand / "steam.exe").exists():
            return cand
    return None


def steam_user_id():
    """SteamID64 of the currently logged-in Steam user (registry)."""
    if os.name == "nt":
        try:
            import winreg

            key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam\ActiveProcess")
            val, _ = winreg.QueryValueEx(key, "ActiveUser")
            winreg.CloseKey(key)
            return str(int(val) + 76561197960265728)
        except Exception:
            pass
    return "0"


def search_store(term):
    """Steam store search -> [{id, name}, ...]."""
    try:
        data = http_get_json(STORE_SEARCH, {"term": term, "l": "english", "cc": "US"}) or {}
    except Exception as e:
        log(f"Steam store search failed: {e}", "warn")
        return []
    out = []
    for item in (data.get("items") or [])[:15]:
        try:
            out.append({"id": int(item.get("id")), "name": str(item.get("name") or "")})
        except (TypeError, ValueError):
            continue
    return out


def _pick_windows_exe(launch):
    for key in sorted(launch or {}):
        entry = launch[key] if isinstance(launch[key], dict) else {}
        oslist = (entry.get("config") or {}).get("oslist", "windows") or ""
        if "windows" in oslist or oslist == "":
            exe = str(entry.get("executable") or "")
            if exe.lower().endswith(".exe"):
                return exe.replace("\\", "/")
    return None


def _sanitize_relpath(rel):
    parts = [sanitize_segment(p) for p in str(rel).replace("\\", "/").split("/") if p not in ("", ".")]
    return "/".join(parts) if parts else "game.exe"


def app_info(appid):
    """steamcmd.net metadata: name, installdir, launch executable, first depot."""
    try:
        data = http_get_json(f"{STEAMCMD_INFO}/{int(appid)}") or {}
    except Exception as e:
        log(f"steamcmd info for {appid} failed: {e}", "warn")
        return None
    root = (data.get("data") or {}).get(str(appid)) or {}
    if not root:
        return None
    common = root.get("common") or {}
    cfg = root.get("config") or {}
    name = str(common.get("name") or f"App {appid}")
    installdir = sanitize_segment(str(cfg.get("installdir") or name))
    exe = _pick_windows_exe(cfg.get("launch"))
    if not exe:
        exe = installdir + ".exe"
    exe = _sanitize_relpath(exe)
    depots = root.get("depots") or {}
    depot = next((str(k) for k in depots if str(k).isdigit()), None)
    return {
        "appid": int(appid),
        "name": name,
        "installdir": installdir,
        "executable": exe,
        "depot_id": depot,
    }


# ── appmanifest ───────────────────────────────────────────────────────────────

_ACF_TEMPLATE = '''"AppState"
{{
\t"appid"\t\t"{appid}"
\t"universe"\t\t"1"
\t"LauncherPath"\t\t"{launcher}"
\t"name"\t\t"{name}"
\t"StateFlags"\t\t"1026"
\t"installdir"\t\t"{installdir}"
\t"LastUpdated"\t\t"0"
\t"LastPlayed"\t\t"0"
\t"SizeOnDisk"\t\t"0"
\t"StagingSize"\t\t"1073741824"
\t"buildid"\t\t"0"
\t"LastOwner"\t\t"{owner}"
\t"DownloadType"\t\t"1"
\t"UpdateResult"\t\t"4"
\t"BytesToDownload"\t\t"1073741824"
\t"BytesDownloaded"\t\t"27262976"
\t"BytesToStage"\t\t"1073741824"
\t"BytesStaged"\t\t"27262976"
\t"TargetBuildID"\t\t"0"
\t"AutoUpdateBehavior"\t\t"0"
\t"AllowOtherDownloadsWhileRunning"\t\t"0"
\t"ScheduledAutoUpdate"\t\t"0"
\t"InstalledDepots"
\t{{
\t}}
\t"StagedDepots"
\t{{{staged}
\t}}
\t"UserConfig"
\t{{
\t}}
\t"MountedConfig"
\t{{
\t}}
}}
'''

_STAGED_DEPOT_TEMPLATE = '''
\t\t"{depot_id}"
\t\t{{
\t\t\t"manifest"\t\t"0"
\t\t\t"size"\t\t"1073741824"
\t\t\t"dlcappid"\t\t"0"
\t\t}}'''


_ACF_INSTALLED_TEMPLATE = '''"AppState"
{{
\t"appid"\t\t"{appid}"
\t"universe"\t\t"1"
\t"LauncherPath"\t\t"{launcher}"
\t"name"\t\t"{name}"
\t"StateFlags"\t\t"4"
\t"installdir"\t\t"{installdir}"
\t"LastUpdated"\t\t"{last_updated}"
\t"LastPlayed"\t\t"{last_played}"
\t"SizeOnDisk"\t\t"{size_on_disk}"
\t"StagingSize"\t\t"0"
\t"buildid"\t\t"{buildid}"
\t"LastOwner"\t\t"{owner}"
\t"DownloadType"\t\t"0"
\t"UpdateResult"\t\t"0"
\t"BytesToDownload"\t\t"{bytes_total}"
\t"BytesDownloaded"\t\t"{bytes_total}"
\t"BytesToStage"\t\t"{bytes_stage}"
\t"BytesStaged"\t\t"{bytes_stage}"
\t"TargetBuildID"\t\t"{buildid}"
\t"AutoUpdateBehavior"\t\t"0"
\t"AllowOtherDownloadsWhileRunning"\t\t"0"
\t"ScheduledAutoUpdate"\t\t"0"
\t"InstalledDepots"
\t{{
\t\t"{depot_id}"
\t\t{{
\t\t\t"manifest"\t\t"{manifest}"
\t\t\t"size"\t\t"{depot_size}"
\t\t}}
\t}}
\t"UserConfig"
\t{{
\t}}
\t"MountedConfig"
\t{{
\t}}
}}
'''


def write_appmanifest(appid, name, installdir, root, depot_id=None, style="installed"):
    """Write appmanifest_<appid>.acf into <root>/steamapps.

    style="installed" mimics a fully installed game (StateFlags 4, complete
    byte counts, InstalledDepots) — what current Discord detection appears to
    look for. style="downloading" mimics a partial download (StateFlags 1026,
    StagedDepots), the older 2026 recipe.

    Returns (path, created) — created=False when a real manifest already
    exists (never overwrite the user's genuine files).
    """
    steamapps = Path(root) / "steamapps"
    steamapps.mkdir(parents=True, exist_ok=True)
    acf = steamapps / f"appmanifest_{appid}.acf"
    if acf.exists():
        return acf, False
    launcher = str(Path(root) / "steam.exe").replace("/", "\\\\")
    now = int(time.time())
    common = dict(
        appid=int(appid),
        launcher=launcher,
        name=name.replace('"', "'"),
        installdir=installdir,
        owner=steam_user_id(),
        last_updated=now - 86400,
        last_played=now - 172800,
    )
    if style == "downloading":
        staged = _STAGED_DEPOT_TEMPLATE.format(depot_id=depot_id) if depot_id else ""
        content = _ACF_TEMPLATE.format(staged=staged, **common)
    else:
        size = 60_000_000_000
        content = _ACF_INSTALLED_TEMPLATE.format(
            size_on_disk=size,
            buildid=now % 100_000_000,
            bytes_total=size,
            bytes_stage=size - 5_000_000_000,
            depot_id=depot_id or "0",
            manifest=str(now * 7919 % 10**19),
            depot_size=size // 2,
            **common,
        )
    acf.write_text(content, encoding="utf-8")
    return acf, True