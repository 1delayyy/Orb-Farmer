"""Lightweight single-quest watcher: poll, report, claim at 100%.

    python monitor_quest.py <quest_id> [minutes]

Used while a fake game is already being beaten by the real Discord client
(client-side binding worked), so no staging/beat loop is needed — only eyes
and a claim hand. Survives per-route rate limits by backing off on 429.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from discord_api import DiscordAPI, DiscordError
from util import log, set_token_mask

if len(sys.argv) < 2:
    raise SystemExit("usage: python monitor_quest.py <quest_id> [minutes]")
QUEST_ID = sys.argv[1]
MINUTES = float(sys.argv[2]) if len(sys.argv) > 2 else 25.0


def main():
    tok = (Path(__file__).resolve().parent / "farmed" / "token.txt").read_text(encoding="utf-8").strip()
    set_token_mask(tok)
    api = DiscordAPI(tok, {})
    end = time.time() + MINUTES * 60
    while time.time() < end:
        try:
            data = api.list_quests()
        except DiscordError as e:
            log(f"watcher: poll bounced ({e.status}) — backing off", "dim")
            time.sleep(45)
            continue
        q = next((x for x in data.get("quests", []) if str(x.get("id")) == QUEST_ID), None)
        if q is None:
            log("watcher: quest left the list (claimed/expired?) — standing down", "ok")
            return
        us = q.get("user_status") or {}
        tasks = ((q.get("config") or {}).get("task_config_v2") or {}).get("tasks") or {}
        target = float((tasks.get("PLAY_ON_DESKTOP") or {}).get("target") or 900)
        prog = float(((us.get("progress") or {}).get("PLAY_ON_DESKTOP") or {}).get("value") or 0)
        log(f"watcher: {prog:.0f}/{target:.0f}s ({prog / target * 100:.1f}%)", "info")
        if us.get("completed_at") or prog >= target:
            if us.get("claimed_at"):
                log("watcher: already claimed — nothing to do", "ok")
                return
            try:
                api.claim_reward(q)
                log("watcher: CLAIMED — orbs landed", "ok")
            except DiscordError as e:
                body = e.body or {}
                if e.status == 400 and (body.get("captcha_key") or body.get("captcha_sitekey")):
                    log("watcher: complete — captcha door: press Claim Reward in Discord", "warn")
                else:
                    log(f"watcher: claim failed: {e}", "warn")
            return
        time.sleep(60)
    log("watcher: window over, standing down", "dim")


if __name__ == "__main__":
    main()