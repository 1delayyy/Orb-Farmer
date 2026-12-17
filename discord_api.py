"""Discord REST client (stdlib only) + the public detectable-games cache.

Endpoints used (all v9):
    GET  /users/@me                      verify token
    GET  /quests/@me                     my quests
    POST /quests/{id}/enroll             accept a quest
    POST /quests/{id}/heartbeat          play/stream progress beat
    POST /quests/{id}/video-progress     video watch timestamp
    POST /quests/{id}/claim-reward       claim the reward (fallback: /quests/@me/{id}/claim)
    GET  /applications/detectable        public game DB with executable names
    GET  /applications/public            app metadata by id
"""
from __future__ import annotations

import base64
import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from util import CACHE, ROOT, log, read_json, write_json

API_BASE = "https://discord.com/api/v9"
CLIENT_VERSION = "1.0.9236"
BUILD_NUMBER = 539951
NATIVE_BUILD_NUMBER = 81687
CHROME_VERSION = "158.0.8127.18"


class DiscordError(Exception):
    def __init__(self, status, body):
        self.status = status
        self.body = body if isinstance(body, dict) else {}
        self.code = self.body.get("code")
        self.message = self.body.get("message") or str(body)[:200]
        super().__init__(f"HTTP {status}: code {self.code} — {self.message}")


def _windows_os_version():
    try:
        return f"10.0.{sys.getwindowsversion().build}"
    except Exception:
        return "10.0.22631"


def _windows_timezone():
    if os.name != "nt":
        return None
    try:
        import winreg

        key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\TimeZoneInformation")
        name, _ = winreg.QueryValueEx(key, "TimeZoneKeyName")
        winreg.CloseKey(key)
        mapping = {
            "W. Europe Standard Time": "Europe/Berlin",
            "GTB Standard Time": "Europe/Athens",
            "Romance Standard Time": "Europe/Paris",
            "Central Europe Standard Time": "Europe/Budapest",
            "GMT Standard Time": "Europe/London",
            "Greenwich Standard Time": "UTC",
            "UTC": "UTC",
            "Eastern Standard Time": "America/New_York",
            "Central Standard Time": "America/Chicago",
            "Mountain Standard Time": "America/Denver",
            "Pacific Standard Time": "America/Los_Angeles",
        }
        return mapping.get(name)
    except Exception:
        return None


def load_token(config=None, cli=None):
    """Resolve the user token: CLI flag > env > token file. Strips 'Bot ' prefixes."""
    tok = cli or os.environ.get("DISCORD_TOKEN") or ""
    if not tok and config:
        tf = config.get("token_file")
        if tf:
            p = Path(tf)
            if not p.is_absolute():
                p = ROOT / tf
            try:
                tok = p.read_text(encoding="utf-8").strip()
            except Exception:
                tok = ""
    tok = re.sub(r"^Bot\s+", "", tok.strip(), flags=re.IGNORECASE).strip()
    return tok or None


QUESTS_CACHE = CACHE / "quests.json"


def save_quest_cache(data):
    """Keep the latest /quests/@me payload so clamped windows still have a tab."""
    try:
        write_json(QUESTS_CACHE, {"saved": time.time(), "data": data})
    except OSError:
        pass


def load_quest_cache():
    return read_json(QUESTS_CACHE)


class DiscordAPI:
    def __init__(self, token=None, config=None):
        self.token = (token or "").strip() or None
        self.config = config or {}
        self._last_call = 0.0
        self._next_slot = 0.0  # scarce-route scheduling: ~1 successful call per hour
        self.fingerprint = self._load_fingerprint()

    def scarce_wait(self):
        """Sleep until the next scarce-route slot (list/enrol/claim drip ~1/hour)."""
        wait = self._next_slot - time.monotonic()
        if wait > 0:
            log(f"scarce-route slot opens in {wait:.0f}s", "dim")
            time.sleep(wait)

    def scarce_ready(self):
        """True when a scarce-route slot is open right now (nothing armed)."""
        return self._next_slot <= time.monotonic()

    def reset_slot(self):
        """Forget the in-process slot schedule — next call gets a fresh server
        verdict instead of trusting the last Retry-After (slots can spring open
        earlier than advertised; the 05:41 enrol slipped through 21 s after a
        3208 s warning)."""
        self._next_slot = 0.0

    # ── fingerprint / headers ────────────────────────────────────────────────

    def _load_fingerprint(self):
        """Stable per-install identity so Discord keeps seeing the same device."""
        path = CACHE / "fingerprint.json"
        fp = read_json(path)
        if fp and fp.get("launch_id"):
            return fp
        import uuid

        fp = {
            "launch_id": str(uuid.uuid4()),
            "launch_signature": str(uuid.uuid4()),
            "heartbeat_session_id": str(uuid.uuid4()),
            "session_id": str(uuid.uuid4()),
            "locale": self.config.get("locale") or "en-US",
            "timezone": self.config.get("timezone") or _windows_timezone() or "UTC",
            "chrome_version": CHROME_VERSION,
            "os_version": _windows_os_version(),
        }
        fp["user_agent"] = (
            f"Mozilla/5.0 (Windows NT {fp['os_version']}; Win64; x64) AppleWebKit/537.36 "
            f"(KHTML, like Gecko) discord/{CLIENT_VERSION} Chrome/{fp['chrome_version']} "
            f"Electron/37.6.0 Safari/537.36"
        )
        write_json(path, fp)
        return fp

    def _headers(self, token):
        fp = self.fingerprint
        props = {
            "os": "Windows",
            "browser": "Discord Client",
            "release_channel": "stable",
            "client_version": CLIENT_VERSION,
            "os_version": fp["os_version"],
            "os_arch": "x64",
            "app_arch": "x64",
            "system_locale": fp["locale"],
            "has_client_mods": False,
            "client_launch_id": fp["launch_id"],
            "browser_user_agent": fp["user_agent"],
            "browser_version": fp["chrome_version"],
            "os_sdk_version": fp["os_version"].split(".")[-1],
            "client_build_number": BUILD_NUMBER,
            "native_build_number": NATIVE_BUILD_NUMBER,
            "client_event_source": None,
            "launch_signature": fp["launch_signature"],
            "client_heartbeat_session_id": fp["heartbeat_session_id"],
            "client_app_state": "focused",
        }
        h = {
            "User-Agent": fp["user_agent"],
            "Accept": "application/json",
            "Content-Type": "application/json",
            "x-super-properties": base64.b64encode(json.dumps(props).encode()).decode(),
            "x-debug-options": "bugReporterEnabled",
            "x-discord-locale": fp["locale"],
            "x-discord-timezone": fp["timezone"],
            "Origin": "https://discord.com",
            "Referer": "https://discord.com/channels/@me",
            "Sec-Fetch-Dest": "empty",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Site": "same-origin",
        }
        if token:
            h["Authorization"] = token
        return h

    # ── transport ────────────────────────────────────────────────────────────

    def request(self, method, path, body=None, params=None, auth=None, attempts=4, timeout=25, route="scarce", no_wait=False):
        """auth: None = use self.token, True/False forces on/off.

        route="scarce"  — list/enrol/claim-style calls: this account's bucket
                          refills slowly and bursts re-arm the long Retry-After,
                          so space them ~a minute apart.
        route="fast"    — heartbeat/video-progress beats: plentiful, client-like 30 s / 8 s cadence.
        no_wait=True    — scarce route: never sleep inside the caller; an armed slot
                          (or a 429) raises DiscordError(429) right away so the caller
                          can defer (cached tab, next poll cycle, ...).
        """
        url = path if path.startswith("http") else API_BASE + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        data = json.dumps(body).encode() if body is not None else None
        token = self.token if auth is None else (self.token if auth else None)
        headers = self._headers(token)

        if route == "scarce":
            if no_wait:
                if not self.scarce_ready():
                    wait = self._next_slot - time.monotonic()
                    raise DiscordError(429, {"message": f"scarce-route slot opens in {wait:.0f}s"})
            else:
                self.scarce_wait()
        gap = random.uniform(1.5, 3.0)
        wait = self._last_call + gap - time.monotonic()
        if wait > 0:
            time.sleep(wait)

        last_err = None
        for attempt in range(attempts):
            self._last_call = time.monotonic()
            req = urllib.request.Request(url, data=data, method=method, headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    raw = resp.read()
                    if not raw:
                        return {}
                    if route == "scarce":
                        self._next_slot = time.monotonic() + 3300  # ~1 successful call / hour
                    return json.loads(raw.decode("utf-8"))
            except urllib.error.HTTPError as e:
                raw = e.read()
                try:
                    parsed = json.loads(raw.decode("utf-8")) if raw else {}
                except Exception:
                    parsed = {"message": raw.decode("utf-8", "replace")[:200]}
                if e.code == 429:
                    retry_after = e.headers.get("Retry-After") if e.headers else None
                    try:
                        delay = float(retry_after) if retry_after else 5.0
                    except ValueError:
                        delay = 5.0
                    if route == "scarce" and token:
                        # authenticated bucket: arm the next slot, then defer or wait
                        log(f"rate limited — next slot in {delay:.0f}s", "warn")
                        self._next_slot = time.monotonic() + min(delay, 3600)
                        if no_wait:
                            raise DiscordError(429, parsed or {"message": f"next slot in {delay:.0f}s"})
                    else:
                        # unauthenticated or fast route: short breath, retry in place
                        time.sleep(min(delay, 90))
                    continue
                if 500 <= e.code < 600:
                    last_err = DiscordError(e.code, parsed)
                    time.sleep(2 ** attempt)
                    continue
                raise DiscordError(e.code, parsed)
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                last_err = e
                time.sleep(1 + attempt)
        if isinstance(last_err, DiscordError):
            raise last_err
        raise DiscordError(0, {"message": str(last_err or "request failed")})

    # ── endpoints ────────────────────────────────────────────────────────────

    def me(self):
        return self.request("GET", "/users/@me")

    def list_quests(self, no_wait=False):
        data = self.request("GET", "/quests/@me", no_wait=no_wait)
        if isinstance(data, dict) and data:
            save_quest_cache(data)  # every success keeps the offline tab warm
        return data

    def enroll(self, quest_raw, no_wait=False):
        qid = quest_raw["id"]
        body = {
            "location": 11,
            "is_targeted": False,
            "metadata_sealed": None,
            "traffic_metadata_raw": quest_raw.get("traffic_metadata_raw"),
            "traffic_metadata_sealed": quest_raw.get("traffic_metadata_sealed"),
        }
        return self.request("POST", f"/quests/{qid}/enroll", body, no_wait=no_wait)

    def claim_reward(self, quest_raw):
        qid = quest_raw["id"]
        config = quest_raw.get("config") or {}
        rewards = config.get("rewards_config") or {}
        platforms = rewards.get("platforms") if isinstance(rewards, dict) else None
        platform = platforms[0] if isinstance(platforms, list) and platforms else 0
        body = {
            "platform": platform,
            "location": 11,
            "is_targeted": False,
            "metadata_raw": None,
            "metadata_sealed": None,
        }
        if quest_raw.get("traffic_metadata_raw"):
            body["traffic_metadata_raw"] = quest_raw["traffic_metadata_raw"]
        if quest_raw.get("traffic_metadata_sealed"):
            body["traffic_metadata_sealed"] = quest_raw["traffic_metadata_sealed"]
        try:
            return self.request("POST", f"/quests/{qid}/claim-reward", body)
        except DiscordError as e:
            if e.status == 404:  # older endpoint shape
                return self.request("POST", f"/quests/@me/{qid}/claim", body)
            raise

    def heartbeat(self, quest_id, application_id, terminal=False):
        return self.request(
            "POST",
            f"/quests/{quest_id}/heartbeat",
            {"application_id": str(application_id or ""), "terminal": bool(terminal)},
            route="fast",
        )

    def video_progress(self, quest_id, timestamp):
        return self.request(
            "POST", f"/quests/{quest_id}/video-progress", {"timestamp": round(float(timestamp), 6)},
            route="fast",
        )

    # ── public game database ─────────────────────────────────────────────────

    def detectable(self):
        """Discord's public list of games it can detect (~25k entries, cached 24h)."""
        path = CACHE / "detectable.json"
        cached = read_json(path)
        if cached and time.time() - float(cached.get("fetched", 0)) < 86400:
            return cached.get("data") or []
        try:
            data = self.request("GET", "/applications/detectable", auth=False, attempts=2, timeout=40, route="fast")
        except DiscordError as e:
            if cached:
                log(f"detectable refresh failed ({e}); using cached copy", "warn")
                return cached.get("data") or []
            raise
        if not isinstance(data, list):
            if cached:
                return cached.get("data") or []
            raise DiscordError(0, {"message": "unexpected detectable response"})
        write_json(path, {"fetched": time.time(), "data": data})
        return data

    def public_application(self, app_id):
        try:
            data = self.request("GET", "/applications/public", params={"application_ids": app_id}, auth=False)
        except DiscordError:
            data = self.request("GET", "/applications/public", params={"application_ids": app_id}, auth=True)
        if isinstance(data, list) and data:
            return data[0]
        return {}


def pick_executable(game):
    """Best win32 executable name Discord expects for a detectable game entry."""
    execs = [e for e in (game.get("executables") or []) if isinstance(e, dict)]
    win = [e for e in execs if str(e.get("os", "")).lower() in ("win32", "windows")]
    pool = win or execs
    non_launcher = [e for e in pool if not e.get("is_launcher")]
    pick = (non_launcher or pool or [None])[0]
    if not pick:
        return None
    name = str(pick.get("name") or "")
    name = name.replace("/", os.sep).replace("\\", os.sep)
    leaf = os.path.basename(name.strip())
    if not leaf:
        return None
    if not leaf.lower().endswith(".exe") and os.sep not in name:
        leaf += ".exe"
    return leaf