#!/usr/bin/env python3
"""Orb Farmer — fool Discord's quest game detection and farm the orbs.

Discord decides "are you playing?" by scanning your process list for the game's
expected executable name (and, for some newer Steam quests, by checking Steam's
steamapps folder for an appmanifest). This tool creates exactly that: renamed
copies of trusted system executables (plus a fake Steam manifest when needed),
lets your real Discord client do the detecting and reporting, monitors
progress over the REST API when you give it a user token, and claims the
reward for you.

Run  python questfarmer.py  with no arguments for the interactive menu.
"""
from __future__ import annotations

import argparse
import json
import os
import random
import sys
import time
from argparse import Namespace
from pathlib import Path

import control
import discord_api
import epic_mode
import faker
import quests
import steam_mode
from discord_api import DiscordAPI, DiscordError, load_token, pick_executable
from util import (
    C,
    ROOT,
    bar,
    ensure_dirs,
    enable_vt,
    hidden_input,
    human_dur,
    log,
    paint,
    pick_from_list,
    pid_alive,
    read_json,
    say,
    set_token_mask,
    write_json,
)

INTERACTIVE = bool(sys.stdin and sys.stdin.isatty())

DEFAULT_CONFIG = {
    "token_file": "farmed/token.txt",   # where the user token is stored
    "default_minutes": 15,              # duration for token-less fake runs
    "poll_seconds": 600,                # progress-check cadence (scarce route: keep it slow)
    "api_claims": False,                # claim via API? (False = leave to in-app click-pass)
    "auto_claim": True,                 # claim rewards automatically (needs token)
    "auto_delete": True,                # remove fake games after a run
    "linger_minutes": 0,                # keep fakes running N min after completion
    "fallback_after_seconds": 120,      # client-side idle time before headless takeover
    "server_first": False,               # skip the client window: play quests beat server-side right away (--server)
    "orbs_only": True,                  # sweep only quests whose reward carries orbs
    "steam_mode": "auto",               # auto | always | never
    "steam_path": None,                 # override Steam directory auto-detection
    "epic_root": None,                  # override Epic library root (default D:/C:\Epic Games)
    "base_exe": "auto",                 # auto | cmd | pythonw | compile | notepad
    "locale": None,                     # x-discord-locale (null = en-US)
    "timezone": None,                   # x-discord-timezone (null = auto)
}

EPILOG = """\
examples:
  python questfarmer.py                          interactive menu
  python questfarmer.py token                    save your Discord user token
  python questfarmer.py list                     show your quests + progress
  python questfarmer.py run                      fake + monitor + claim all quests
  python questfarmer.py run --game "Dota 2"      fake one game by name (no token needed)
  python questfarmer.py run --quest 123456789    run a single quest id
  python questfarmer.py pick --server            pick + beat server-side immediately (no staging wait)
  python questfarmer.py run --preview            dry-run the plan (no staging/beats/claims)
  python questfarmer.py doctor                   offline health check
  python questfarmer.py claim                    claim finished quests
  python questfarmer.py clean --all              remove every fake game

How it works: Discord scans the Windows process list for the game's expected
.exe name (e.g. overwatch.exe) and — for some newer Steam quests — checks
steamapps/ for an appmanifest_<appid>.acf. We place renamed copies of a
trusted system executable (and a realistic fake manifest when needed), let
your Discord desktop app do the detecting, then claim the orbs.
"""


class ResolveError(Exception):
    pass


def _expired(view):
    ea = view.get("expires_at")
    if not ea:
        return False
    from datetime import datetime, timezone

    try:
        dt = datetime.fromisoformat(str(ea).replace("Z", "+00:00"))
    except ValueError:
        return False
    return dt < datetime.now(timezone.utc)


# ── config ────────────────────────────────────────────────────────────────────

def load_config():
    path = ROOT / "config.json"
    cfg = dict(DEFAULT_CONFIG)
    if path.exists():
        user = read_json(path)
        if isinstance(user, dict):
            cfg.update(user)
    else:
        write_json(path, cfg)
    return cfg


def token_path(config):
    p = Path(config.get("token_file", "farmed/token.txt"))
    return p if p.is_absolute() else ROOT / p


def require_api(config, args):
    token = load_token(config, getattr(args, "token", None))
    if not token:
        say("No Discord token found.", C.YELLOW)
        say("  python questfarmer.py token      — save one (walks you through it)", C.DIM)
        say("  or set DISCORD_TOKEN / pass --token", C.DIM)
        return None
    set_token_mask(token)
    return DiscordAPI(token, config)


# ── game resolution ───────────────────────────────────────────────────────────

def find_games(db, query, limit=10):
    q = (query or "").lower().strip()
    if not q:
        return []
    exact, alias, start, contains = [], [], [], []
    for g in db:
        if not isinstance(g, dict):
            continue
        name = str(g.get("name", "")).lower()
        aliases = [str(a).lower() for a in (g.get("aliases") or [])]
        if name == q:
            exact.append(g)
        elif q in aliases:
            alias.append(g)
        elif name.startswith(q):
            start.append(g)
        elif q in name:
            contains.append(g)
    seen, out = set(), []
    for g in exact + alias + start + contains:
        gid = g.get("id")
        if gid in seen:
            continue
        seen.add(gid)
        out.append(g)
        if len(out) >= limit:
            break
    return out


def _decide_prefer(config, args):
    if getattr(args, "steam", False):
        return "steam"
    if getattr(args, "no_steam", False):
        return "plain"
    mode = str(config.get("steam_mode", "auto")).lower()
    if mode == "never":
        return "plain"
    if mode == "always":
        return "always"
    return "auto"


def resolve_game(api, config, name=None, app_id=None, app_name=None, prefer="auto", interactive=False):
    """Figure out what fake to build for a game/quest.

    Returns spec: {game_name, exe_name, steam_info, appid, mode}
    """
    db = api.detectable()
    game = None
    if app_id:
        game = next((g for g in db if str(g.get("id")) == str(app_id)), None)
    if game is None and (name or app_name):
        results = find_games(db, name or app_name)
        if results:
            if interactive and len(results) > 1:
                game = pick_from_list(
                    results,
                    lambda g: f"{g.get('name')}   [steam sku: {_sku_of(g) or '—'}]",
                )
                if game is None:
                    game = results[0]  # EOF/quit → take the best match
            else:
                game = results[0]
                if len(results) > 1:
                    log(f"matched '{game.get('name')}' out of {len(results)} candidates", "dim")

    exe_name = pick_executable(game) if game else None
    steam_skus = [
        str(s["id"])
        for s in (game or {}).get("third_party_skus") or []
        if isinstance(s, dict) and s.get("distributor") == "steam" and s.get("id")
    ]
    root = steam_mode.steam_path(config)
    steam_infos = []
    if root:
        for sku in steam_skus[:3]:
            info = steam_mode.app_info(int(sku))
            if info:
                steam_infos.append(info)
                log(
                    f"steam metadata: '{info['name']}' appid {info['appid']} "
                    f"installdir '{info['installdir']}' exe '{info['executable']}'",
                    "dim",
                )
    steam_sku = steam_skus[0] if steam_skus else None
    steam_info = steam_infos[0] if steam_infos else None

    mode = None
    if prefer == "plain":
        mode = "plain" if exe_name else None
    elif prefer in ("steam", "always"):
        if root and steam_infos:
            mode = "steam"
    elif prefer == "auto":
        if root and steam_infos:
            mode = "steam"
        elif _sku_of(game, "epic"):
            mode = "epic"

    if mode is None and exe_name:
        mode = "plain"
        if prefer in ("steam", "always") and not root:
            log("Steam not found — falling back to plain process mode", "warn")

    if mode is None and root:
        query = name or app_name or ""
        results = steam_mode.search_store(query) if query else []
        if results:
            chosen = results[0]
            if interactive and len(results) > 1:
                chosen = pick_from_list(results, lambda r: f"{r['name']}  (AppID {r['id']})") or results[0]
            info = steam_mode.app_info(chosen["id"])
            if info:
                steam_info = info
                mode = "steam"
                game_name = info["name"]
                if not exe_name:
                    exe_name = None  # steam mode uses steam_info's executable

    if mode is None and interactive:
        try:
            manual = input(paint("  exe name Discord should see (e.g. game.exe): ", C.CYAN) if INTERACTIVE else "  exe name: ")
        except (EOFError, KeyboardInterrupt):
            manual = ""
        manual = manual.strip()
        if manual:
            exe_name = manual if manual.lower().endswith(".exe") else manual + ".exe"
            mode = "plain"

    if mode is None:
        raise ResolveError(f"could not resolve an executable for '{name or app_name or app_id}'")

    game_name = (game or {}).get("name") or (steam_info or {}).get("name") or name or app_name or "Game"
    return {
        "game_name": str(game_name),
        "exe_name": exe_name,
        "steam_info": steam_info if mode == "steam" else None,
        "steam_infos": steam_infos if mode == "steam" else [],
        "appid": (steam_info or {}).get("appid"),
        "mode": mode,
    }


def _sku_of(game, distributor="steam"):
    if not game:
        return None
    for s in game.get("third_party_skus") or []:
        if isinstance(s, dict) and s.get("distributor") == distributor and s.get("id"):
            return str(s["id"])
    return None


# ── fake lifecycle ────────────────────────────────────────────────────────────

def _start_fake(spec, state, config):
    """Build + launch the fake for a resolved spec (plain / steam / epic).

    Steam mode stages every resolved SKU (manifest + install folder + exe) and
    runs each executable, so quests keyed to any of a game's appids bind.
    """
    preference = config.get("base_exe", "auto")
    if spec["mode"] == "epic":
        try:
            rec = epic_mode.prepare(spec["game_name"], spec["exe_name"], root=config.get("epic_root"))
            pids = epic_mode.start(rec)
            rec["pid"] = pids[0] if pids else None
            rec["pids"] = pids
            faker.add_item(state, rec)
            return rec
        except Exception as e:
            log(f"epic staging failed ({e}) — falling back to plain mode", "warn")
            spec = dict(spec, mode="plain")

    root = steam_mode.steam_path(config) if spec["mode"] == "steam" else None
    infos = spec.get("steam_infos") or ([spec["steam_info"]] if spec.get("steam_info") else [])
    recs = [
        faker.make_fake(
            spec["game_name"], spec["exe_name"],
            mode="steam", steam_root=root, steam_info=info, preference=preference,
        )
        for info in infos
    ] or [faker.make_fake(spec["game_name"], spec["exe_name"], mode="plain", preference=preference)]
    if len(infos) > 1:
        log(f"staging {len(infos)} steam manifests: {[i['appid'] for i in infos]}", "dim")

    rec = recs[0]
    pids = []
    for r in recs:
        pids += [faker.launch(r["exe_path"], r["base_kind"], r.get("env"))]
    rec["pids"] = pids
    rec["pid"] = pids[0] if pids else None
    if len(recs) > 1:
        rec["steam_sub"] = recs[1:]
        rec["created"] = [p for r in recs for p in r["created"]]
        rec["exes"] = [r["exe_path"] for r in recs]
    faker.add_item(state, rec)
    return rec


def _fake_alive(rec):
    pids = rec.get("pids") or [rec.get("pid")]
    return any(pid_alive(p) for p in pids if p)


def _fake_relaunch(rec):
    if rec.get("mode") == "epic":
        pids = epic_mode.start(rec)
    else:
        pids = []
        for r in [rec] + (rec.get("steam_sub") or []):
            pids += [faker.launch(r["exe_path"], r["base_kind"], r.get("env"))]
    rec["pid"] = pids[0] if pids else rec.get("pid")
    rec["pids"] = pids
    return pids


def _fake_cleanup(rec):
    if rec.get("mode") == "epic":
        epic_mode.stop(rec, kill=True)
        return
    subs = [rec] + (rec.get("steam_sub") or [])
    for p in rec.get("pids") or []:
        if pid_alive(p):
            faker.stop_pid(p)
    for r in subs:
        faker.cleanup_record(r, kill=False)


# ── display helpers ───────────────────────────────────────────────────────────

def _print_quest_table(views, header="Quests"):
    say()
    say(f"  {header}", C.BOLD)
    for i, v in enumerate(views, 1):
        if quests.is_complete(v):
            state = paint("complete — claimable", C.GREEN)
        elif v["enrolled"]:
            state = paint("in progress", C.CYAN)
        else:
            state = paint("available", C.GRAY)
        note = "" if quests.supported(v) else "  (" + quests.NOTES.get(v["kind"], "skipped") + ")"
        orbs = f"  +{v['orbs']:.0f} orbs" if v.get("orbs") else ""
        say(
            f"  {i:2d}) {v['name'][:44]:<44} {v['kind']:<10} {bar(v['progress_sec'], v['target_sec'])} "
            f"{human_dur(v['progress_sec'])}/{human_dur(v['target_sec'])}  {state}{orbs}{note}"
        )
    say()


def _server_progress(response, task_key):
    prog = (response or {}).get("progress")
    if not isinstance(prog, dict):
        return None
    entry = prog.get(task_key)
    if isinstance(entry, dict):
        try:
            return float(entry.get("value"))
        except (TypeError, ValueError):
            return None
    return None


# ── commands ──────────────────────────────────────────────────────────────────

def cmd_token(args, config):
    ensure_dirs()
    say()
    say("  Discord user token setup", C.BOLD)
    say("  How to get it:", C.DIM)
    say("   1. open https://discord.com/app in a browser and log in", C.DIM)
    say("   2. press F12 → Network tab, click anything in Discord", C.DIM)
    say("   3. find a request to /api/v9/... → Request Headers → authorization", C.DIM)
    say("   4. copy that value (it is your token). Keep it private!", C.DIM)
    say()
    tok = (args.token or hidden_input("  paste token: ")).strip()
    if not tok:
        say("  nothing entered — skipped", C.YELLOW)
        return
    api = DiscordAPI(tok, config)
    try:
        me = api.me()
    except DiscordError as e:
        log(f"token rejected: {e}", "error")
        return
    path = token_path(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(tok, encoding="utf-8")
    set_token_mask(tok)
    log(f"saved token for {me.get('username', '?')} → {path}", "ok")


def _fetch_views(api):
    """Live tab when a slot is open; the cached tab when it isn't. Never parks."""
    try:
        data = api.list_quests(no_wait=True)
    except DiscordError as e:
        c = discord_api.load_quest_cache() or {}
        saved = float(c.get("saved") or 0)
        age = time.time() - saved if saved else None
        if c.get("data") and age is not None and age < 6 * 3600:
            log(f"live list deferred ({e}) — cached tab is {age / 60:.0f} min old", "dim")
            data = c["data"]
        elif c.get("data") and age is not None and age < 14 * 86400:
            log(
                f"live list deferred ({e}) — cached tab is {age / 86400:.1f} days old; "
                f"states may have moved since, the run's polls correct them",
                "warn",
            )
            data = c["data"]
        else:
            raise
    views, meta = quests.parse_quest_list(data)
    blocked = meta.get("enrollment_blocked_until")
    if blocked:
        log(f"new quest enrolment blocked until {blocked} (daily cap)", "warn")
    return views, meta


def cmd_list(args, config):
    api = require_api(config, args)
    if not api:
        return
    try:
        views, meta = _fetch_views(api)
    except DiscordError as e:
        say(f"Quest tab unavailable and nothing cached yet: {e}", C.YELLOW)
        return
    if getattr(args, "json", False):
        print(json.dumps([{k: v for k, v in x.items() if k != "raw"} for x in views], indent=2))
        return
    if not views:
        say("No quests on your account right now.", C.YELLOW)
        return
    _print_quest_table(views)


def _live_status(max_age=6):
    """Fresh status of a running session ('done'/stale counts as none)."""
    st = control.read_status(max_age=max_age)
    if st and st.get("state") == "done":
        return None
    return st


def cmd_ctl(args, config):
    """Steer a live session from any window: ctl stop|pause|resume|skip|switch <t>|status|list|quit."""
    what = (args.ctl_cmd or "status").lower()
    arg = args.ctl_arg or ""
    st = _live_status()
    if what in ("status", "list"):
        for _ in range(12):
            if st:
                break
            time.sleep(0.5)
            st = _live_status()
        if not st:
            say("No live session right now — start one with  pick --now / run --now / relay.py", C.DIM)
            return
        pct = st.get("pct")
        say(
            f"  session [{st.get('state')}]  {st.get('quest') or '—'}  "
            + (f"{pct:5.1f}%" if pct is not None else "—"),
            C.CYAN,
        )
        queue = st.get("queue") or []
        if queue:
            say("  queue: " + ", ".join(f"{k + 1}) {q[:26]}" for k, q in enumerate(queue[:12])), C.DIM)
            cur = st.get("idx")
            if isinstance(cur, int) and 0 <= cur < len(queue):
                say(f"  current: #{cur + 1} {queue[cur][:40]}", C.DIM)
        return
    if not st:
        say("No live session to steer — start one with  pick --now / run --now / relay.py", C.DIM)
        return
    control.send_command(what, arg)
    line = f"{what} {arg}".strip()
    log(f"ctl: '{line}' sent — a live session picks it up within ~2 s", "dim")


def cmd_claim(args, config):
    api = require_api(config, args)
    if not api:
        return
    data = api.list_quests()
    views, _ = quests.parse_quest_list(data)
    claimables = [v for v in views if quests.is_complete(v)]
    if not claimables:
        say("Nothing to claim — no completed quests right now.", C.YELLOW)
        return
    ok = 0
    for v in claimables:
        try:
            api.claim_reward(v["raw"])
            log(f"claimed reward for '{v['name']}' — check the Orbs Shop!", "ok")
            ok += 1
        except DiscordError as e:
            log(f"claim failed for '{v['name']}': {e}", "warn")
    say(f"  {ok}/{len(claimables)} claimed.", C.GREEN if ok else C.YELLOW)


def cmd_clean(args, config):
    state = faker.load_state()
    if getattr(args, "all", False):
        n = len(state["items"])
        for rec in list(state["items"]):
            faker.cleanup_record(rec, kill=True)
            faker.remove_item(state, rec)
        log(f"removed {n} fake game(s)", "ok")
        return
    swept = faker.sweep(state)
    running = faker.running_items(state)
    log(f"swept {swept} orphaned fake(s)", "ok" if swept else "dim")
    if running:
        for rec in running:
            log(f"still running: '{rec['game']}' (pid {rec.get('pid')}) — use clean --all to force-remove", "dim")


def cmd_status(args, config):
    state = faker.load_state()
    items = state.get("items") or []
    say()
    say("  Fake games", C.BOLD)
    if not items:
        say("   none recorded", C.DIM)
    for rec in items:
        alive = pid_alive(rec.get("pid"))
        started = rec.get("started")
        age = human_dur(time.time() - started) if started else "?"
        mark = paint("running", C.GREEN) if alive else paint("dead", C.RED)
        say(f"   {rec.get('game', '?'):<30} {rec.get('mode', '?'):<6} pid {rec.get('pid')}  {mark}  ({age})")
    say()
    token = load_token(config, getattr(args, "token", None))
    if token:
        set_token_mask(token)
        api = DiscordAPI(token, config)
        try:
            data = api.list_quests()
        except DiscordError as e:
            log(f"quest fetch failed: {e}", "warn")
            return
        views, _ = quests.parse_quest_list(data)
        if views:
            _print_quest_table(views, header="Quests")
    else:
        say("  (no token — quest progress not shown; run `token` to enable it)", C.DIM)


# ── offline diagnostics & config ──────────────────────────────────────────────

def _config_file():
    return ROOT / "config.json"


def cmd_config(args, config):
    action = getattr(args, "config_action", "show") or "show"
    path = _config_file()
    if action == "show":
        say(f"  effective config ({path}):", C.BOLD)
        print(json.dumps(config, indent=2, sort_keys=True))
        return
    if action != "sync":
        say(f"Unknown config action: {action}", C.YELLOW)
        return
    raw = read_json(path) if path.exists() else {}
    if not isinstance(raw, dict):
        raw = {}
    added = [k for k in DEFAULT_CONFIG if k not in raw]
    if not added and path.exists():
        say("  config.json already contains every default key — nothing to sync.", C.GREEN)
        return
    merged = dict(raw)
    for k, v in DEFAULT_CONFIG.items():
        merged.setdefault(k, v)
    backup = None
    if path.exists():
        import shutil

        backup = path.with_name(path.name + ".bak")
        shutil.copy2(path, backup)
    write_json(path, merged)
    if added:
        say(f"  added {len(added)} missing default key(s): {', '.join(added)}", C.GREEN)
    else:
        say("  created config.json from defaults.", C.GREEN)
    if backup:
        say(f"  previous file backed up to {backup.name}", C.DIM)


def cmd_doctor(args, config):
    """Offline health check — no Discord API calls, no scarce-route usage."""
    results = []

    def check(ok, label, detail, warn=False):
        results.append(ok)
        color = C.GREEN if ok else (C.YELLOW if warn else C.RED)
        mark = "PASS" if ok else ("WARN" if warn else "FAIL")
        say(f"  [{mark}] {label:<26} {detail}", color)

    check(
        sys.version_info >= (3, 9),
        "python >= 3.9",
        sys.version.split()[0],
        warn=sys.version_info < (3, 9),
    )

    path = _config_file()
    raw = read_json(path) if path.exists() else {}
    if not isinstance(raw, dict):
        raw = {}
    missing = [k for k in DEFAULT_CONFIG if k not in raw]
    check(
        path.exists(),
        "config.json",
        str(path) if path.exists() else "missing — defaults will be created",
        warn=not path.exists(),
    )
    check(
        not missing,
        "config defaults",
        "all default keys present"
        if not missing
        else f"{len(missing)} missing: {', '.join(missing)} — run `config sync`",
        warn=bool(missing),
    )

    tp = token_path(config)
    token_ok = False
    if tp.exists():
        token_ok = bool(tp.read_text(encoding="utf-8", errors="replace").strip())
    check(token_ok, "discord token", f"saved at {tp}" if token_ok else "missing — run `token`", warn=not token_ok)

    farmed = ROOT / "farmed"
    farmed_ok = farmed.is_dir() and os.access(farmed, os.W_OK)
    check(farmed_ok, "farmed/ writable", str(farmed), warn=not farmed_ok)

    cache = farmed / "cache" / "quests.json"
    if cache.exists():
        saved = 0.0
        try:
            saved = float((read_json(cache) or {}).get("saved") or 0)
        except Exception:
            saved = 0.0
        age = time.time() - saved if saved else time.time() - cache.stat().st_mtime
        check(age < 6 * 3600, "quest cache", f"{age / 60:.0f} min old", warn=age >= 6 * 3600)
    else:
        check(False, "quest cache", "none yet — first list/pick will fetch", warn=True)

    state = faker.load_state()
    items = []
    if isinstance(state, dict):
        items = state.get("items") or []
    alive = 0
    for it in items:
        pids = it.get("pids") or ([it.get("pid")] if it.get("pid") else [])
        if any(pid_alive(p) for p in pids):
            alive += 1
    check(
        not items,
        "staged fakes",
        f"{len(items)} record(s) left ({alive} alive) — run `clean` to remove" if items else "none",
        warn=bool(items),
    )

    discord_running = None
    try:
        import subprocess

        out = subprocess.check_output(
            ["tasklist", "/FI", "IMAGENAME eq Discord.exe"],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=10,
        )
        discord_running = "Discord.exe" in out
    except Exception:
        discord_running = None
    if discord_running is None:
        say("  [INFO] Discord desktop             could not check the process list", C.DIM)
    else:
        check(
            discord_running,
            "Discord desktop",
            "running"
            if discord_running
            else "not running — classic client lane won't count (server beats still work)",
            warn=not discord_running,
        )

    say()
    if all(results):
        say("  all checks passed.", C.GREEN)
    else:
        say(f"  {results.count(False)} check(s) need attention.", C.YELLOW)


def cmd_selftest(args, config):
    """Offline parser tests — no network, no API calls."""

    def base_raw(qid="1000000000000000000"):
        return {
            "id": qid,
            "config": {
                "messages": {"quest_name": "Test Quest", "game_title": "Test Game"},
                "application": {"id": "42", "name": "Test Game"},
                "rewards_config": {"rewards": [{"orb_quantity": 700}]},
                "tasks": {"PLAY_ON_DESKTOP": {"target": 900, "applications": [{"id": "123"}]}},
            },
            "user_status": {"progress": {"PLAY_ON_DESKTOP": {"value": 120}}},
        }

    failures = []

    def test(name, fn):
        try:
            fn()
        except Exception as e:
            failures.append(name)
            say(f"  [FAIL] {name}: {e}", C.RED)
        else:
            say(f"  [PASS] {name}", C.GREEN)

    def t_play():
        v = quests.parse_quest(base_raw())
        assert v["kind"] == "play", v["kind"]
        assert v["target_sec"] == 900, v["target_sec"]
        assert v["app_id"] == "123", v["app_id"]
        assert v["orbs"] == 700, v["orbs"]
        assert v["progress_sec"] == 120, v["progress_sec"]
        assert v["enrolled"] is True
        assert quests.supported(v) and not quests.is_complete(v)

    def t_video_v2_list():
        raw = base_raw("1000000000000000001")
        raw["config"].pop("tasks")
        raw["config"]["taskConfigV2"] = {"tasks": [{"key": "WATCH_VIDEO", "target_seconds": 55}]}
        raw["user_status"] = {}
        v = quests.parse_quest(raw)
        assert v["kind"] == "video", v["kind"]
        assert v["target_sec"] == 55, v["target_sec"]
        assert v["enrolled"] is False
        assert quests.supported(v)

    def t_console():
        raw = base_raw("1000000000000000002")
        raw["config"]["tasks"] = {"PLAY_ON_XBOX": {"target": 900}, "PLAY_ON_PLAYSTATION": {"target": 900}}
        raw["user_status"] = {}
        v = quests.parse_quest(raw)
        assert v["kind"] == "console", v["kind"]
        assert not quests.supported(v)

    def t_activity_and_unknown():
        raw = base_raw("1000000000000000003")
        raw["config"]["tasks"] = {"ACHIEVEMENT_IN_ACTIVITY": {"target": 1}}
        v = quests.parse_quest(raw)
        assert v["kind"] == "achievement" and not quests.supported(v)
        raw["config"]["tasks"] = {"SOME_NEW_TASK": {"target": 5}}
        v = quests.parse_quest(raw)
        assert v["kind"] == "unknown" and not quests.supported(v)

    def t_empty():
        v = quests.parse_quest({"id": "1000000000000000004"})
        assert v["name"] == "1000000000000000004"
        assert v["kind"] == "unknown" and v["orbs"] == 0 and not v["enrolled"]

    def t_list_meta():
        payload = {
            "quests": [base_raw()],
            "excluded_quests": [{"id": "999"}],
            "quest_enrollment_blocked_until": 123,
        }
        views, meta = quests.parse_quest_list(payload)
        assert len(views) == 1
        assert meta["excluded"] == [{"id": "999"}]
        assert meta["enrollment_blocked_until"] == 123

    say("  running offline parser self-tests…", C.DIM)
    for name, fn in [
        ("play desktop arm", t_play),
        ("video taskConfigV2 list", t_video_v2_list),
        ("console arms skipped", t_console),
        ("activity + unknown skipped", t_activity_and_unknown),
        ("empty quest defensive parse", t_empty),
        ("list payload + meta", t_list_meta),
    ]:
        test(name, fn)
    say()
    if failures:
        say(f"  {len(failures)} self-test(s) failed.", C.RED)
        raise SystemExit(1)
    say("  all self-tests passed.", C.GREEN)


def cmd_run(args, config):
    ensure_dirs()
    token = load_token(config, getattr(args, "token", None))
    if token:
        set_token_mask(token)
        run_with_token(DiscordAPI(token, config), config, args)
    else:
        if getattr(args, "preview", False):
            log("--preview needs a token; nothing staged", "warn")
            return
        if getattr(args, "headless", False):
            log("--headless needs a token; ignoring it", "warn")
        run_without_token(config, args)


def cmd_pick(args, config):
    """Interactive selection: numbered list of farmable quests, type numbers/ids."""
    ensure_dirs()
    api = require_api(config, args)
    if not api:
        return
    try:
        views, meta = _fetch_views(api)
    except DiscordError as e:
        say(f"Quest tab unavailable and nothing cached yet: {e}", C.YELLOW)
        return

    farmable, claimed_n, expired_n = [], 0, 0
    for v in views:
        if (v["raw"].get("user_status") or {}).get("claimed_at"):
            claimed_n += 1
            continue
        if not quests.supported(v):
            continue
        if _expired(v):
            expired_n += 1
            continue
        farmable.append(v)
    log(
        f"pick: {len(farmable)} selectable — {claimed_n} claimed, {expired_n} expired skipped",
        "dim",
    )
    if not farmable:
        say("Nothing selectable — everything is claimed, expired or unsupported.", C.YELLOW)
        log("pick: nothing selectable in the tab", "dim")
        return

    say()
    say("  Quests you can pick:", C.BOLD)
    for i, v in enumerate(farmable, 1):
        if quests.is_complete(v):
            state = "complete — claim pass"
        elif v.get("enrolled"):
            state = f"{human_dur(v['progress_sec'])}/{human_dur(v['target_sec'])} played"
        else:
            state = "available (not enrolled)"
        orbs = f" +{v['orbs']:.0f}o" if v.get("orbs") else "  [no orbs]"
        say(f"  {i:2d}) {v['name'][:42]:<42} {v['kind']:<11} {state:<24}{orbs}  id {v['id']}")

    also = [
        v
        for v in views
        if not ((v["raw"].get("user_status") or {}).get("claimed_at"))
        and not _expired(v)
        and not quests.supported(v)
    ]
    if also:
        say()
        say("  also in your tab — not farmable from this PC:", C.DIM)
        for v in also[:10]:
            orbs = f" +{v['orbs']:.0f}o" if v.get("orbs") else ""
            note = quests.NOTES.get(v["kind"], v["kind"])
            say(f"     {v['name'][:40]:<40} {note:<46}{orbs}", C.DIM)
        if len(also) > 10:
            say(f"     …and {len(also) - 10} more", C.DIM)

    say()
    say("  type numbers (comma/space separated), an id, or 'a' for all — Enter cancels:", C.BOLD)
    try:
        line = input(paint("  select> ", C.CYAN)).strip().lower()
    except (EOFError, KeyboardInterrupt):
        line = ""
    if not line or line in ("q", "quit", "cancel"):
        say("  cancelled", C.DIM)
        return
    if line in ("a", "all"):
        picked = list(farmable)
        if bool(config.get("orbs_only", True)) and not getattr(args, "all_rewards", False):
            kept = [v for v in picked if v.get("orbs")]
            dropped = [v for v in picked if not v.get("orbs")]
            if dropped:
                names = ", ".join(v["name"][:28] for v in dropped[:8])
                more = "…" if len(dropped) > 8 else ""
                log(
                    f"orbs-only auto-run: skipping {len(dropped)} non-orb quest(s): {names}{more}",
                    "dim",
                )
            picked = kept
            if not picked:
                say("Nothing left after the orbs-only filter — --all-rewards to include the rest.", C.YELLOW)
                log("pick: selection empty after the orbs-only filter", "dim")
                return
    else:
        by_token = {}
        for i, v in enumerate(farmable, 1):
            by_token[str(i)] = v["id"]
            by_token[v["id"]] = v["id"]
        by_id = {v["id"]: v for v in farmable}
        picked, bad, seen = [], [], set()
        for t in line.replace(",", " ").split():
            qid = by_token.get(t)
            if qid in by_id and qid not in seen:
                seen.add(qid)
                picked.append(by_id[qid])
            elif qid not in by_id:
                bad.append(t)
        if bad:
            say(f"  ignored: {', '.join(bad)}", C.YELLOW)
    if not picked:
        say("  nothing selected", C.DIM)
        return
    say(
        "  selected: " + ", ".join(v["name"][:24] for v in picked[:6]) + (" …" if len(picked) > 6 else ""),
        C.GREEN,
    )
    if getattr(args, "now", False):
        # beats-now lane via the session controller: stop/pause/resume/skip/
        # switch/status/quit live from this terminal, or `ctl …` from any window
        import relay

        entries = []
        for v in picked:
            if not v.get("enrolled"):
                try:
                    api.enroll(v["raw"], no_wait=True)
                    v["enrolled"] = True
                    log(f"pick --now: enrolled in '{v['name']}' — ready to beat", "ok")
                except DiscordError as e:
                    log(
                        f"pick --now: '{v['name']}' needs enrolment first ({e}) — "
                        f"accept it in Discord, or re-run --now once a slot is open",
                        "warn",
                    )
                    continue
            kind = v.get("kind")
            entries.append(
                (
                    v["id"],
                    v["name"],
                    str(v["app_id"]) if (kind == "play" and v.get("app_id")) else None,
                    kind,
                    float(v.get("target_sec") or (120 if kind == "video" else 900)),
                )
            )
        if not entries:
            log("pick --now: nothing beatable after the enrolment attempts", "warn")
            return
        relay.run_serial(api, entries, targets=farmable, interactive=True)
        return
    args.quest = [v["id"] for v in picked]
    run_with_token(api, config, args, views=views)


def cmd_enrol(args, config):
    """Bulk-enrol every un-enrolled supported quest — drip-paced, on purpose."""
    ensure_dirs()
    api = require_api(config, args)
    if not api:
        return
    try:
        views, meta = _fetch_views(api)
    except DiscordError as e:
        say(f"Quest tab unavailable and nothing cached yet: {e}", C.YELLOW)
        return
    orbs_only = bool(getattr(args, "orbs_only", False))
    todo = [
        v for v in views
        if not v["enrolled"] and quests.supported(v) and not _expired(v)
        and (not orbs_only or v.get("orbs"))
    ]
    if not todo:
        say("Every supported quest is already enrolled — nothing to do.", C.GREEN)
        return
    say(f"Enrolment queue — {len(todo)} quest(s), one per scarce slot:", C.BOLD)
    for i, v in enumerate(todo, 1):
        tag = f" +{v['orbs']:.0f}o" if v.get("orbs") else ""
        say(f"  {i}) {v['name'][:44]:<44} {v['kind']:<8}{tag}")
    attempts = max(1, int(getattr(args, "attempts", 10) or 10))

    def enrol_one(v):
        for attempt in range(attempts):
            api.reset_slot()  # fresh server verdict per attempt, never an in-process park
            try:
                api.enroll(v["raw"], no_wait=True)
                return "done"
            except DiscordError as e:
                if e.status == 404 or e.code == 260017:
                    log(f"'{v['name']}': expired/gone ({e}) — skipped", "warn")
                    return "failed"
                if e.status in (400, 403):
                    log(f"'{v['name']}': rejected ({e}) — stopping the sweep", "warn")
                    return "blocked"
                log(f"'{v['name']}': attempt {attempt + 1}/{attempts} — {e}", "dim")
                if attempt + 1 < attempts:
                    time.sleep(60)
        log(f"'{v['name']}': still rate-limited — deferred (re-run enrol later)", "warn")
        return "deferred"

    tally = {"done": 0, "failed": 0, "deferred": 0}
    done_views = []
    stop = False
    for v in todo:
        if stop:
            tally["deferred"] += 1
            continue
        r = enrol_one(v)
        if r == "done":
            v["enrolled"] = True
            done_views.append(v)
            tally["done"] += 1
            log(f"enrolled in '{v['name']}' — {tally['done']}/{len(todo)}", "ok")
        elif r == "failed":
            tally["failed"] += 1
        else:
            if r == "blocked":
                stop = True
            tally["deferred"] += 1

    # patch the cached tab so pick/run see the new enrolments immediately;
    # the next live list replaces the cache with server truth
    if done_views:
        c = discord_api.load_quest_cache() or {}
        data = c.get("data")
        if isinstance(data, dict):
            ids = {v["id"] for v in done_views}
            patched = 0
            for q in data.get("quests") or []:
                if str(q.get("id")) in ids and not q.get("user_status"):
                    q["user_status"] = {"enrolled_locally": True, "completed_at": None}
                    patched += 1
            discord_api.save_quest_cache(data)
            log(f"cached tab patched ({patched} row(s)) — pick now shows them enrolled", "dim")
    log(
        f"enrol wrap — {tally['done']} enrolled, {tally['failed']} expired/skipped, {tally['deferred']} deferred",
        "ok",
    )


# ── token-less flow ───────────────────────────────────────────────────────────

def run_without_token(config, args):
    api = DiscordAPI(None, config)  # unauthenticated: detectable DB only
    name = getattr(args, "game", None)
    if not name:
        if not INTERACTIVE:
            raise SystemExit("pass --game \"Name\" (or run the menu) — no token means no quest list")
        try:
            query = input(paint("  search game: ", C.CYAN)).strip()
        except (EOFError, KeyboardInterrupt):
            return
        results = find_games(api.detectable(), query, 12)
        if not results:
            say("  nothing found in Discord's game database", C.YELLOW)
            return
        chosen = pick_from_list(results, lambda g: f"{g.get('name')}   [steam sku: {_sku_of(g) or '—'}]")
        if not chosen:
            return
        name = chosen.get("name")

    prefer = _decide_prefer(config, args)
    try:
        spec = resolve_game(
            api, config, name=name, prefer=prefer,
            interactive=INTERACTIVE and not getattr(args, "game", None),
        )
    except ResolveError as e:
        log(str(e), "error")
        return

    minutes = float(getattr(args, "minutes", None) or config.get("default_minutes", 15))
    state = faker.load_state()
    try:
        rec = _start_fake(spec, state, config)
    except (OSError, ResolveError) as e:
        say(f"  staging failed: {e}", C.YELLOW)
        say("  Steam/Epic folders often want an admin terminal — or use the", C.DIM)
        say("  token flow (menu 9 / pick --now), which needs no staging at all.", C.DIM)
        return
    pid = rec["pid"]

    say()
    say(f"  Faking '{rec['game']}' ({spec['mode']} mode, {rec['base_kind']} base, pid {pid})", C.BOLD, C.GREEN)
    say(f"  Window: {human_dur(minutes * 60)} of play time (+ buffer)", C.DIM)
    first_exe = (rec.get("exes") or [rec.get("exe_path") or ""])[0]
    say(f"  Discord should now see process '{Path(first_exe).name}' in its game scan.", C.DIM)
    say("  If the quest % stays at 0 for >2 min: restart Discord once, then re-run.", C.DIM)
    say()
    say("  Reminder: accept the quest in Discord (quest bar / Discover → Quests)", C.DIM)
    say("            and keep the Discord desktop app open while this runs.", C.DIM)
    say()

    total = minutes * 60
    end = time.time() + total + max(10.0, min(90.0, minutes * 6))
    step = 10 if end - time.time() < 180 else 60
    next_report = time.time() + step
    relaunches = 0
    while time.time() < end:
        if not _fake_alive(rec):
            if relaunches < 3:
                relaunches += 1
                pids = _fake_relaunch(rec)
                pid = pids[0] if pids else pid
                faker.save_state(state)
                log(f"fake died — relaunched (pid {pid})", "warn")
                end = time.time() + total + max(10.0, min(90.0, minutes * 6))
            else:
                log("fake keeps dying — aborting", "error")
                break
        now = time.time()
        if now >= next_report:
            next_report = now + step
            log(f"'{rec['game']}' running — {human_dur(end - now)} left in the window", "dim")
        time.sleep(2)

    if getattr(args, "no_clean", False):
        say(f"  Kept running: {rec['exe_path']}  (pid {pid})", C.DIM)
        say("  Remove later with:  python questfarmer.py clean --all", C.DIM)
    elif config.get("auto_delete", True):
        faker.cleanup_record(rec, kill=True)
        faker.remove_item(state, rec)
        log("cleaned up the fake game", "ok")
    else:
        say("  auto_delete is off — fake left running. Clean with:  python questfarmer.py clean --all", C.DIM)

    say()
    say("  Time's up! Open Discord → Discover → Quests (or the quest bar)", C.BOLD)
    say("  and press  Claim Reward  to collect your orbs.", C.BOLD, C.GREEN)


# ── token flow ────────────────────────────────────────────────────────────────

def _server_first(config, args):
    """Start server-side beats right away, skipping the client-side window?"""
    return bool(getattr(args, "server", False)) or bool(config.get("server_first", False))


def _preview_plan(config, args, selected, enrol_queue):
    """Dry-run plan for the token flow: no staging, beats, enrolments or claims."""
    say()
    say("  DRY RUN — nothing will be staged, beaten, enrolled or claimed.", C.BOLD, C.CYAN)
    now = bool(getattr(args, "now", False)) or bool(getattr(args, "headless", False))
    server_first = _server_first(config, args)
    fallback = int(float(config.get("fallback_after_seconds", 120)))
    for v in selected:
        orbs = f" +{v['orbs']:.0f}o" if v.get("orbs") else ""
        if quests.is_complete(v):
            lane = "claim pass (API)" if config.get("api_claims") else "claim pass (in-app button)"
        elif v["kind"] == "video":
            lane = "video watch-time beats"
        elif not v["enrolled"]:
            lane = "enrol first (scarce slot), then server beats"
        elif now:
            lane = "headless server beats (--now/--headless)"
        elif server_first:
            lane = "server beats first (--server/server_first)"
        else:
            lane = f"classic fake install → {fallback}s client window → server beats fallback"
        progress = f"{human_dur(v['progress_sec'])}/{human_dur(v['target_sec'])}"
        say(f"  • {v['name'][:44]:<44} {v['kind']:<6} {progress:<18}{orbs:<8}→ {lane}", C.DIM)
    if enrol_queue:
        names = ", ".join(v["name"][:28] for v in enrol_queue[:6])
        more = "…" if len(enrol_queue) > 6 else ""
        log(f"preview: {len(enrol_queue)} enrolment(s) would drip through open scarce slots: {names}{more}", "dim")
    log(
        f"preview: api_claims={bool(config.get('api_claims', False))}, "
        f"auto_delete={bool(config.get('auto_delete', True))}, "
        f"orbs_only={bool(config.get('orbs_only', True))}",
        "dim",
    )
    say("  Re-run without --preview to execute this plan.", C.DIM)


def run_with_token(api, config, args, views=None):
    if views is None:
        views, meta = _fetch_views(api)
    else:
        meta = {}

    wanted = [str(x) for x in (getattr(args, "quest", None) or [])]
    for v in views:
        if not quests.supported(v) and (not wanted or v["id"] in wanted):
            log(f"'{v['name']}': {quests.NOTES.get(v['kind'], 'skipped')}", "dim")

    if wanted:
        selected = [v for v in views if v["id"] in wanted]
        missing = set(wanted) - {v["id"] for v in selected}
        if missing:
            log(f"no quest with id: {', '.join(sorted(missing))}", "warn")
        no_orb = [v for v in selected if not v.get("orbs")]
        if no_orb:
            log(
                f"{len(no_orb)} selected quest(s) carry no orb reward — explicit pick, running anyway",
                "dim",
            )
    else:
        selected = [v for v in views if quests.supported(v) and not quests.is_complete(v)]
        finished = [
            v for v in views
            if quests.is_complete(v) and not (v["raw"].get("user_status") or {}).get("claimed_at")
        ]
        if finished:
            log(f"{len(finished)} completed-but-unclaimed quest(s) — claim pass only", "dim")
            selected += finished
        skipped_done = sum(
            1 for v in views
            if quests.is_complete(v) and (v["raw"].get("user_status") or {}).get("claimed_at")
        )
        if skipped_done:
            log(f"{skipped_done} already-completed-and-claimed quest(s) — skipped", "dim")

    if not selected:
        say("Nothing to run — no supported quests right now.", C.YELLOW)
        log("selection empty: no supported, unfinished quests in the tab", "dim")
        if views:
            _print_quest_table(views)
        else:
            say("Accept one in Discord (quest bar / Discover → Quests) and run again.", C.DIM)
        return

    _print_quest_table(selected, header="Selected")
    stale = [v for v in selected if _expired(v)]
    if stale:
        names = ", ".join(v["name"][:28] for v in stale[:8])
        more = "…" if len(stale) > 8 else ""
        log(f"expired campaigns skipped (no enrol slot wasted): {names}{more}", "dim")
    selected = [v for v in selected if not _expired(v)]
    # explicit --quest / pick targeting outranks the sweep's orbs-only policy
    if bool(config.get("orbs_only", True)) and not wanted and not getattr(args, "all_rewards", False):
        kept = [v for v in selected if v.get("orbs")]
        dropped = [v for v in selected if not v.get("orbs")]
        if dropped:
            names = ", ".join(v["name"][:28] for v in dropped[:8])
            more = "…" if len(dropped) > 8 else ""
            log(f"orbs-only filter: skipping {len(dropped)} non-orb quest(s): {names}{more}", "dim")
        selected = kept
        if not selected:
            say("Nothing left after the orbs-only filter — --all-rewards to include the rest.", C.YELLOW)
            log(
                "selection empty after filters: everything left is claimed, expired or non-orb — "
                "--all-rewards to include the rest",
                "dim",
            )
            return
    games = sum(1 for v in selected if v["kind"] == "play")
    vids = sum(1 for v in selected if v["kind"] == "video")
    log(f"sweeping {games} game quest(s) + {vids} video quest(s)", "dim")

    # enrol anything not accepted yet — deferred into the monitor loop: each
    # enrolment is a scarce-route call (~1/hour), so it rides the poll cycles
    # instead of blocking staging and beats up front
    enrol_queue = [v for v in selected if not v["enrolled"] and not quests.is_complete(v)]
    if enrol_queue:
        log(f"{len(enrol_queue)} quest(s) await enrolment — one per open slot", "dim")

    if getattr(args, "preview", False):
        _preview_plan(config, args, selected, enrol_queue)
        return

    prefer = _decide_prefer(config, args)
    state = faker.load_state()
    items = []
    for v in selected:
        it = {
            "view": v,
            "done": quests.is_complete(v),
            "failed": False,
            "claimed": False,
            "needs_manual": False,
            "fake": None,
            "headless": False,
            "video": False,
            "relaunches": 0,
            "next_beat": 0.0,
            "last_beat": 0.0,
            "seeded": v["progress_sec"],
            "started_wall": time.time(),
            "local_cur": v["progress_sec"],
            "switched": False,
            "fake_started": None,
        }
        if it["done"]:
            items.append(it)
            continue
        if v["kind"] == "play":
            if not v["enrolled"]:
                it["headless"] = True  # beats stay gated until the enrol drip lands it
                log(f"'{v['name']}': awaiting enrolment — beats start once enrolled", "dim")
            elif getattr(args, "now", False) or getattr(args, "headless", False):
                it["headless"] = True
                log(f"'{v['name']}': headless heartbeats (--now/--headless)", "info")
            elif _server_first(config, args):
                it["headless"] = True
                log(
                    f"'{v['name']}': server-side beats first (--server) — "
                    f"client window skipped, counting starts now",
                    "info",
                )
            else:
                try:
                    spec = resolve_game(
                        api, config,
                        name=v["app_name"], app_id=v["app_id"], app_name=v["name"],
                        prefer=prefer, interactive=INTERACTIVE,
                    )
                except ResolveError as e:
                    log(f"'{v['name']}': {e} — riding server-side beats only", "warn")
                    it["headless"] = True
                    it["last_beat"] = 0.0
                    items.append(it)
                    continue
                try:
                    rec = _start_fake(spec, state, config)
                except (OSError, ResolveError) as e:
                    log(
                        f"'{v['name']}': staging failed ({e}) — riding server-side beats only "
                        f"(an admin terminal can stage the Steam/Epic manifests)",
                        "warn",
                    )
                    it["headless"] = True
                    it["last_beat"] = 0.0
                    items.append(it)
                    continue
                rec["quest_id"] = v["id"]
                pid = rec["pid"]
                it["fake"] = rec
                it["fake_started"] = time.time()
                log(f"faking '{spec['game_name']}' ({spec['mode']} mode, pid {pid}) for '{v['name']}'", "ok")
                first_exe = (rec.get("exes") or [rec.get("exe_path") or ""])[0]
                log(
                    f"Discord should now see '{Path(first_exe).name}' — watch the quest bar; "
                    f"stuck at 0% for >2 min? restart Discord once",
                    "dim",
                )
        elif v["kind"] == "video":
            it["video"] = True
            log(f"watching '{v['name']}' headlessly ({human_dur(v['target_sec'])} of video)", "info")
        items.append(it)

    active = [it for it in items if not it["done"] and not it["failed"]]
    if not active:
        _claim_if_due(api, config, args, items, force=True)
        _summary(items)
        return

    hard_cap = time.monotonic() + 6 * 3600
    poll_every = max(10.0, float(config.get("poll_seconds", 60)))
    fallback_after = float(config.get("fallback_after_seconds", 120))
    last_poll = 0.0
    last_echo = 0.0

    # rolling window: each unfinished quest gets target+grace from the moment
    # its beats actually start — scarce-route slot waits must not eat the clock
    while time.monotonic() < hard_cap and any(not it["done"] and not it["failed"] for it in items):
        now = time.monotonic()

        # video quests: send watch-time beats every ~8 s
        for it in items:
            if not it["video"] or it["done"] or it["failed"] or not it["view"].get("enrolled"):
                continue
            v = it["view"]
            cur = it["seeded"] + (time.time() - it["started_wall"])
            it["local_cur"] = cur
            if now >= it["next_beat"]:
                it["next_beat"] = now + random.uniform(7, 9.5)
                try:
                    r = api.video_progress(v["id"], min(v["target_sec"], cur))
                    server = _server_progress(r, v["task_key"])
                    if server is not None and server > cur:
                        it["seeded"] = server
                        it["started_wall"] = time.time()
                    if r.get("completed_at"):
                        it["done"] = True
                except DiscordError as e:
                    if e.status in (400, 403, 404, 409, 410):
                        log(f"video quest '{v['name']}' unavailable: {e}", "warn")
                        it["failed"] = True

        # headless play quests: heartbeat every 30 s like the real client
        for it in items:
            if not it["headless"] or it["done"] or it["failed"] or not it["view"].get("enrolled"):
                continue
            v = it["view"]
            if now >= it["last_beat"] + 30:
                it["last_beat"] = now
                try:
                    r = api.heartbeat(v["id"], v["app_id"], terminal=False)
                    server = _server_progress(r, v["task_key"])
                    if server is None:
                        keys = list(((r or {}).get("progress") or {}).keys())
                        if keys:
                            log(
                                f"'{v['name']}': server credited keys {keys} — expected {v['task_key']} "
                                f"(desktop arm? enrol location was 11)",
                                "warn",
                            )
                    if server is not None:
                        it["local_cur"] = max(it["local_cur"], server)
                    if r.get("completed_at") or it["local_cur"] >= v["target_sec"]:
                        try:
                            api.heartbeat(v["id"], v["app_id"], terminal=True)
                        except DiscordError:
                            pass
                        it["done"] = True
                        log(f"'{v['name']}' complete!", "ok")
                except DiscordError as e:
                    if e.status in (400, 403, 404, 409, 410):
                        log(f"play quest '{v['name']}' unavailable: {e}", "warn")
                        it["failed"] = True

        # local progress echo — no API cost: the beats already carry server truth
        if now >= last_echo + 90:
            last_echo = now
            for it in items:
                if it["done"] or it["failed"] or not it["headless"]:
                    continue
                v = it["view"]
                if not v.get("enrolled"):
                    continue
                left = max(0.0, v["target_sec"] - it["local_cur"])
                log(
                    f"{v['name'][:34]:<34} {bar(it['local_cur'], v['target_sec'])}  "
                    f"left {human_dur(left)}",
                    "info",
                )

        # client-side window flips on local time alone — polls are scarce and
        # rare now, so the switch must not wait for one
        for it in items:
            v = it["view"]
            if (
                it["fake"]
                and not it["headless"]
                and not it["switched"]
                and it["fake_started"]
                and it["local_cur"] <= it["seeded"]
                and time.time() - it["fake_started"] >= fallback_after
            ):
                it["switched"] = True
                it["headless"] = True
                it["last_beat"] = 0.0
                log(
                    f"'{v['name']}': no client-side movement for {fallback_after:.0f}s — "
                    f"switching to server-side heartbeats",
                    "warn",
                )

        # poll quest progress from the server — only when a scarce slot is
        # open right now; never sleep inside the beat loop
        if now >= last_poll + poll_every and api.scarce_ready():
            try:
                data = api.list_quests(no_wait=True)
            except DiscordError as e:
                log(f"progress poll deferred: {e}", "dim")
                last_poll = time.monotonic() + 240  # scarce route: back off, don't re-hammer
            else:
                last_poll = time.monotonic()  # cadence measured from completion
                fresh, _ = quests.parse_quest_list(data)
                by_id = {v["id"]: v for v in fresh}
                for it in items:
                    v = it["view"]
                    v2 = by_id.get(v["id"])
                    if not v2:
                        continue
                    for key in ("progress_sec", "completed_at", "raw", "enrolled", "task_key", "target_sec"):
                        v[key] = v2[key]
                    if it["fake"] or it["headless"] or it["video"]:
                        left = max(0.0, v["target_sec"] - v["progress_sec"])
                        log(
                            f"{v['name'][:34]:<34} {bar(v['progress_sec'], v['target_sec'])}  "
                            f"left {human_dur(left)}",
                            "info",
                        )
                    if quests.is_complete(v) and not it["done"]:
                        it["done"] = True
                        log(f"'{v['name']}' complete!", "ok")
                # one enrolment per open slot — the drip is the budget
                if enrol_queue:
                    v = enrol_queue.pop(0)
                    try:
                        api.enroll(v["raw"])
                        v["enrolled"] = True
                        log(f"enrolled in '{v['name']}'", "ok")
                    except DiscordError as e:
                        log(f"enrol failed for '{v['name']}': {e}", "warn")

                _claim_if_due(api, config, args, items)

                # keep fakes alive
                for it in items:
                    rec = it["fake"]
                    if rec and not it["done"] and not it["failed"] and not _fake_alive(rec):
                        if it["relaunches"] < 3:
                            it["relaunches"] += 1
                            pids = _fake_relaunch(rec)
                            rec["pid"] = pids[0] if pids else rec.get("pid")
                            log(f"relaunched fake '{rec['game']}' (pid {rec['pid']})", "warn")
                        else:
                            log(f"fake '{rec['game']}' keeps dying — giving up on it", "error")
                            it["failed"] = True
        time.sleep(4)

    for it in items:
        v = it["view"]
        if it["fake"] and not it["done"]:
            log(
                f"'{v['name']}' did not finish in time "
                f"({human_dur(v['progress_sec'])} / {human_dur(v['target_sec'])})",
                "warn",
            )

    _claim_if_due(api, config, args, items, force=True)
    _wrap_fakes(config, args, items)
    _summary(items)


def _claim_if_due(api, config, args, items, force=False):
    auto = bool(config.get("auto_claim", True)) and not getattr(args, "no_claim", False)
    for it in items:
        v = it["view"]
        if it["claimed"] or it["needs_manual"] or it["failed"] or not it["done"]:
            continue
        if (v["raw"].get("user_status") or {}).get("claimed_at"):
            it["claimed"] = True  # long claimed in the app; nothing to do
            continue
        if not bool(config.get("api_claims", False)):
            log(f"'{v['name']}' complete — claim in Discord (click-pass; api_claims is off)", "dim")
            it["needs_manual"] = True
            continue
        if not auto:
            if force:
                log(f"'{v['name']}' is complete — claim it in Discord (auto-claim is off)", "dim")
                it["claimed"] = True
            continue
        try:
            api.claim_reward(v["raw"])
            log(f"claimed reward for '{v['name']}' — orbs added to your balance!", "ok")
            it["claimed"] = True
        except DiscordError as e:
            body = e.body or {}
            if e.status == 400 and (body.get("captcha_key") or body.get("captcha_sitekey")):
                log(
                    f"'{v['name']}': Discord wants a captcha on the API claim — "
                    f"press Claim Reward in the app (it renders the puzzle) to collect",
                    "warn",
                )
                it["needs_manual"] = True
                continue
            log(f"claim failed for '{v['name']}': {e}", "warn")
            if e.status in (400, 403, 409, 401):
                it["claimed"] = True  # don't hammer a rejected claim


def _wrap_fakes(config, args, items):
    fakes = [it["fake"] for it in items if it["fake"]]
    if not fakes:
        return
    linger = getattr(args, "linger", None)
    if linger is None:
        try:
            linger = float(config.get("linger_minutes", 0) or 0)
        except (TypeError, ValueError):
            linger = 0.0
    if linger > 0:
        log(f"holding fake games for {linger:.0f} more minute(s) (real-session tail)", "dim")
        try:
            time.sleep(linger * 60)
        except KeyboardInterrupt:
            pass
    if getattr(args, "no_clean", False):
        for rec in fakes:
            log(
                f"keeping '{rec['game']}' running (pid {rec.get('pid')}) — "
                f"remove later:  python questfarmer.py clean --all",
                "dim",
            )
        return
    state = faker.load_state()
    if config.get("auto_delete", True):
        for rec in fakes:
            _fake_cleanup(rec)
            faker.remove_item(state, rec)
        log("cleaned up fake games", "ok")
    else:
        log("auto_delete is off — fakes left running. Clean with:  python questfarmer.py clean --all", "dim")


def _summary(items):
    claimed = [it["view"]["name"] for it in items if it["claimed"]]
    manual = [it["view"]["name"] for it in items if it.get("needs_manual")]
    pending = [
        it["view"]["name"]
        for it in items
        if it["done"] and not it["claimed"] and not it.get("needs_manual")
    ]
    failed = [it["view"]["name"] for it in items if it["failed"] and not it["done"]]
    say()
    if claimed:
        say(f"  Claimed: {', '.join(claimed)}", C.BOLD, C.GREEN)
    if manual:
        say(f"  Complete — claim in Discord (captcha required): {', '.join(manual)}", C.YELLOW)
    if pending:
        say(f"  Complete, claim manually in Discord: {', '.join(pending)}", C.YELLOW)
    if failed:
        say(f"  Not completed: {', '.join(failed)}", C.DIM)
    if claimed or pending:
        say("  Orbs live in your balance — spend them in the Orbs Shop.", C.DIM)
    say()


# ── menu ──────────────────────────────────────────────────────────────────────

def _ns(**overrides):
    base = dict(
        token=None, quest=[], game=None, minutes=None, steam=False, no_steam=False,
        headless=False, now=False, server=False, no_claim=False, no_clean=False, linger=None, **{"all": False}, json=False,
    )
    base.update(overrides)
    return Namespace(**base)


def menu(config):
    ensure_dirs()
    swept = faker.sweep()
    if swept:
        log(f"swept {swept} orphaned fake game(s) from a previous run", "dim")
    while True:
        say()
        say("  ╭─────────────────────────────────╮", C.MAGENTA)
        say("  │       O R B  F A R M E R        │", C.BOLD, C.MAGENTA)
        say("  ╰─────────────────────────────────╯", C.MAGENTA)
        say(f"   1) pick specific quests  (numbered list — choose what to farm){'' if load_token(config) else '  [token]'}", C.CYAN)
        say(f"   2) auto-run my quests  (fake + monitor + claim){'' if load_token(config) else '  [token]'}")
        say("   3) fake a game by name  (no token needed)")
        say("   4) claim finished quests  [token]")
        say("   5) set up Discord token")
        say("   6) clean up leftover fake games")
        say("   7) status")
        say(f"   8) enrol un-enrolled quests  (bulk accept, drip-paced){'' if load_token(config) else '  [token]'}")
        say(f"   9) pick quests — beat NOW  (headless, controllable){'' if load_token(config) else '  [token]'}", C.CYAN)
        say(f"  10) pick — server-side beats  (no staging, no 2-min wait){'' if load_token(config) else '  [token]'}", C.CYAN)
        say("   0) exit")
        try:
            choice = input(paint("  choice [0-10]: ", C.BOLD)).strip().lower()
        except (EOFError, KeyboardInterrupt):
            break
        try:
            if choice == "1":
                cmd_pick(_ns(), config)
            elif choice in ("2", ""):
                cmd_run(_ns(), config)
            elif choice == "3":
                run_without_token(config, _ns())  # explicitly token-less
            elif choice == "4":
                cmd_claim(_ns(), config)
            elif choice == "5":
                cmd_token(_ns(), config)
            elif choice == "6":
                cmd_clean(_ns(), config)
            elif choice == "7":
                cmd_status(_ns(), config)
            elif choice == "8":
                cmd_enrol(_ns(), config)
            elif choice == "9":
                cmd_pick(_ns(now=True), config)
            elif choice == "10":
                cmd_pick(_ns(server=True), config)
            elif choice in ("0", "q", "quit"):
                break
        except KeyboardInterrupt:
            say("\n  interrupted", C.YELLOW)


# ── entry ─────────────────────────────────────────────────────────────────────

def build_parser():
    parser = argparse.ArgumentParser(
        prog="questfarmer.py",
        description="Orb Farmer — fool Discord's quest game detection and claim the orbs.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=EPILOG,
    )
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--token", help="Discord user token (else farmed/token.txt / DISCORD_TOKEN)")

    sub = parser.add_subparsers(dest="command")

    sub.add_parser("token", parents=[common], help="save & verify your Discord user token")

    p_list = sub.add_parser("list", parents=[common], help="list your quests with progress")
    p_list.add_argument("--json", action="store_true", help="machine-readable output")

    p_run = sub.add_parser("run", parents=[common], help="fake the game(s) and monitor/claim quests")
    p_run.add_argument("--quest", action="append", default=[], metavar="ID", help="run a single quest id (repeatable)")
    p_run.add_argument("--game", metavar="NAME", help="fake a specific game by name (no token needed)")
    p_run.add_argument("--minutes", type=float, help="override duration in minutes (token-less mode)")
    p_run.add_argument("--steam", action="store_true", help="force Steam manifest mode")
    p_run.add_argument("--no-steam", action="store_true", help="force plain process mode")
    p_run.add_argument("--headless", action="store_true", help="play via API heartbeats, no fake process (experimental)")
    p_run.add_argument("--all-rewards", action="store_true", help="include non-orb quests in the sweep")
    p_run.add_argument("--now", action="store_true", help="start beats immediately: headless lane, no staging/slot waits")
    p_run.add_argument("--server", action="store_true", help="server-side beats first: skip fake staging + the client window")
    p_run.add_argument("--no-claim", action="store_true", help="don't auto-claim rewards")
    p_run.add_argument("--no-clean", action="store_true", help="keep fake games running afterwards")
    p_run.add_argument("--linger", type=float, metavar="MIN", help="keep fakes running N minutes after completion")
    p_run.add_argument("--preview", action="store_true", help="dry run: print the plan, stage/beat/enrol/claim nothing")

    p_pick = sub.add_parser("pick", parents=[common], help="pick quests by number/id, then run them")
    p_pick.add_argument("--now", action="store_true", help="beat immediately: headless, serial, no staging/slot waits")
    p_pick.add_argument("--server", action="store_true", help="server-side beats first: skip fake staging + the client window")
    p_pick.add_argument("--all-rewards", action="store_true", help="include non-orb quests when picking all (orbs_only override)")

    p_ctl = sub.add_parser("ctl", parents=[common], help="steer a live session: stop|pause|resume|skip|switch <t>|status|list|quit")
    p_ctl.add_argument("ctl_cmd", nargs="?", default="status")
    p_ctl.add_argument("ctl_arg", nargs="?", default="")

    p_enrol = sub.add_parser("enrol", aliases=["enroll"], parents=[common], help="bulk-enrol every un-enrolled supported quest")
    p_enrol.add_argument("--orbs-only", action="store_true", help="only quests whose reward carries orbs")
    p_enrol.add_argument("--attempts", type=int, default=10, help="retry budget per quest, 60 s apart (default 10)")

    sub.add_parser("claim", parents=[common], help="claim rewards for finished quests")
    sub.add_parser("status", parents=[common], help="show running fakes + quest progress")

    p_clean = sub.add_parser("clean", help="remove leftover fake games")
    p_clean.add_argument("--all", action="store_true", help="kill & delete everything, alive or not")

    sub.add_parser("doctor", help="offline health check: python, config, token, cache, staged fakes")
    p_config = sub.add_parser("config", help="show effective config or sync missing defaults")
    p_config.add_argument("config_action", nargs="?", default="show", choices=["show", "sync"])
    sub.add_parser("selftest", help="run offline parser self-tests (no network)")
    return parser


def main(argv=None):
    enable_vt()
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    config = load_config()
    args = build_parser().parse_args(argv)
    try:
        command = args.command
        if command == "token":
            cmd_token(args, config)
        elif command == "list":
            cmd_list(args, config)
        elif command == "run":
            cmd_run(args, config)
        elif command == "pick":
            cmd_pick(args, config)
        elif command == "ctl":
            cmd_ctl(args, config)
        elif command in ("enrol", "enroll"):
            cmd_enrol(args, config)
        elif command == "claim":
            cmd_claim(args, config)
        elif command == "status":
            cmd_status(args, config)
        elif command == "clean":
            cmd_clean(args, config)
        elif command == "doctor":
            cmd_doctor(args, config)
        elif command == "config":
            cmd_config(args, config)
        elif command == "selftest":
            cmd_selftest(args, config)
        else:
            menu(config)
    except KeyboardInterrupt:
        say("\ninterrupted", C.YELLOW)
        sys.exit(130)


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except BaseException:
        import traceback

        traceback.print_exc()
        if sys.stdin is not None and sys.stdin.isatty():
            try:
                input("\npress Enter to close…")
            except (EOFError, KeyboardInterrupt):
                pass
        raise