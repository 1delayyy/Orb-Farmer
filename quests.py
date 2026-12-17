"""Defensive parsing of /quests/@me responses into a flat view.

Quest configs have shifted shape over time (tasks as dict or list, renamed
fields), so everything is read with fallbacks. Known task keys:

    PLAY_ON_DESKTOP          play a game on this PC      -> our fake process
    WATCH_VIDEO / _ON_MOBILE watch a video headlessly   -> video-progress beats
    PLAY_ACTIVITY            sit inside an activity      -> needs stream key
    ACHIEVEMENT_IN_ACTIVITY  in-game action via linked account
    STREAM_ON_DESKTOP        stream to a voice channel  -> needs real client
    PLAY_ON_XBOX / PLAYSTATION  console variants        -> skipped
"""
from __future__ import annotations

PLAY_KEYS = ("PLAY_ON_DESKTOP",)
VIDEO_KEYS = ("WATCH_VIDEO", "WATCH_VIDEO_ON_MOBILE")
KNOWN_ORDER = PLAY_KEYS + VIDEO_KEYS + (
    "PLAY_ACTIVITY",
    "ACHIEVEMENT_IN_ACTIVITY",
    "STREAM_ON_DESKTOP",
    "PLAY_ON_XBOX",
    "PLAY_ON_PLAYSTATION",
)

_KIND_BY_KEY = {}
for _k in PLAY_KEYS:
    _KIND_BY_KEY[_k] = "play"
for _k in VIDEO_KEYS:
    _KIND_BY_KEY[_k] = "video"
_KIND_BY_KEY["PLAY_ACTIVITY"] = "activity"
_KIND_BY_KEY["ACHIEVEMENT_IN_ACTIVITY"] = "achievement"
_KIND_BY_KEY["STREAM_ON_DESKTOP"] = "stream"
_KIND_BY_KEY["PLAY_ON_XBOX"] = "console"
_KIND_BY_KEY["PLAY_ON_PLAYSTATION"] = "console"

NOTES = {
    "activity": "needs a live voice-channel stream key — skipped",
    "achievement": "needs the game's linked account / Discord Says — skipped",
    "stream": "streaming quests only count from a real desktop client — skipped",
    "console": "console variant — nothing this PC can do — skipped",
    "unknown": "unrecognised task type — skipped",
}


def _task_entries(config):
    tasks = (config or {}).get("tasks")
    if tasks is None:
        # July 2026 move: per-task config lives under config.taskConfigV2.tasks
        # / config.task_config_v2.tasks (both spellings appear in the wild)
        for wrapper in ("taskConfigV2", "task_config_v2"):
            v2 = (config or {}).get(wrapper)
            if isinstance(v2, dict):
                tasks = v2.get("tasks")
                if tasks is not None:
                    break
    entries = []
    if isinstance(tasks, dict):
        for key, val in tasks.items():
            entries.append((str(key), val if isinstance(val, dict) else {}))
    elif isinstance(tasks, list):
        for item in tasks:
            if not isinstance(item, dict):
                continue
            key = item.get("key") or item.get("task") or item.get("task_key") or item.get("type")
            if key:
                entries.append((str(key), item))
                continue
            for inner_key, inner_val in item.items():
                if isinstance(inner_val, dict):
                    entries.append((str(inner_key), inner_val))
                    break
    return entries


def _first_known(entries):
    for known in KNOWN_ORDER:
        for key, val in entries:
            if key == known:
                return key, val
    if entries:
        return entries[0][0], entries[0][1]
    return None, {}


def _to_float(value):
    try:
        f = float(value)
        return f if f > 0 else 0.0
    except (TypeError, ValueError):
        return 0.0


def parse_quest(raw):
    """Flatten one quest object from /quests/@me into a view dict."""
    qid = str(raw.get("id") or "")
    config = raw.get("config") or {}
    if not isinstance(config, dict):
        config = {}
    messages = config.get("messages") or {}
    if not isinstance(messages, dict):
        messages = {}
    application = config.get("application") or {}
    if not isinstance(application, dict):
        application = {}
    rewards = config.get("rewards_config") or {}
    if not isinstance(rewards, dict):
        rewards = {}

    entries = _task_entries(config)
    key, task = _first_known(entries)

    target = 0.0
    if isinstance(task, dict):
        for field in ("target", "target_seconds", "duration", "duration_seconds", "required_seconds"):
            target = _to_float(task.get(field))
            if target:
                break

    app_id = None
    if isinstance(task, dict):
        apps = task.get("applications")
        if isinstance(apps, list) and apps and isinstance(apps[0], dict):
            app_id = str(apps[0].get("id") or "") or None
    if not app_id and application.get("id"):
        app_id = str(application.get("id"))

    name = (
        messages.get("quest_name")
        or messages.get("game_title")
        or application.get("name")
        or qid
    )

    user_status = raw.get("user_status") or {}
    if not isinstance(user_status, dict):
        user_status = {}
    progress = user_status.get("progress") or {}
    if not isinstance(progress, dict):
        progress = {}
    prog = progress.get(key) if key else None
    if isinstance(prog, dict):
        progress_sec = _to_float(prog.get("value"))
    else:
        progress_sec = _to_float(prog)

    completed_at = user_status.get("completed_at") or user_status.get("completedAt")
    kind = _KIND_BY_KEY.get(key or "", "unknown")

    orbs = 0.0
    rewards_list = rewards.get("rewards") or []
    if isinstance(rewards_list, list):
        for r in rewards_list:
            if isinstance(r, dict):
                try:
                    qv = float(r.get("orb_quantity") or 0)
                except (TypeError, ValueError):
                    qv = 0.0
                orbs = max(orbs, qv)

    return {
        "id": qid,
        "name": str(name),
        "task_key": key,
        "kind": kind,
        "target_sec": target or 900.0,
        "app_id": app_id,
        "app_name": str(application.get("name") or name),
        "progress_sec": progress_sec,
        "completed_at": completed_at,
        "enrolled": bool(user_status),
        "orbs": orbs,
        "expires_at": config.get("expires_at"),
        "platforms": rewards.get("platforms") or [],
        "raw": raw,
    }


def is_complete(view):
    return bool(view.get("completed_at")) or view["progress_sec"] >= view["target_sec"] > 0


def supported(view):
    return view["kind"] in ("play", "video")


def parse_quest_list(data):
    """(views, meta) from the /quests/@me payload."""
    quests = data.get("quests") if isinstance(data, dict) else None
    if not isinstance(quests, list):
        quests = []
    views = [parse_quest(q) for q in quests if isinstance(q, dict) and q.get("id")]
    meta = {}
    if isinstance(data, dict):
        meta["excluded"] = data.get("excluded_quests") or []
        meta["enrollment_blocked_until"] = data.get("quest_enrollment_blocked_until")
    return views, meta