# Orb Farmer

**Fool Discord's quest detection, farm the orbs, skip the downloads.**

Orb Farmer completes Discord *quest* campaigns — "play a game for X minutes",
"watch a video for Y seconds" — without installing or playing the games, then
claims the orb rewards. It sweeps your whole quest tab, makes Discord's
detection see each game, plays every quest to 100 %, and cleans up after
itself. Windows-only, Python stdlib only, no client modification.

![Python](https://img.shields.io/badge/python-3.9%2B-blue)
![Platform](https://img.shields.io/badge/platform-Windows-0078d6)
![Dependencies](https://img.shields.io/badge/deps-stdlib%20only-success)
![License](https://img.shields.io/badge/license-MIT-yellow)

## Contents

- [What it does](#what-it-does)
- [How it works](#how-it-works)
- [Quick start](#quick-start)
- [Commands](#commands)
- [Session control](#session-control)
- [Configuration](#configuration)
- [Quest types covered](#quest-types-covered)
- [Anti-virus friendliness](#anti-virus-friendliness)
- [Verified numbers](#verified-numbers)
- [Troubleshooting](#troubleshooting)
- [Privacy & security](#privacy--security)
- [Project layout](#project-layout)
- [Credits / prior art](#credits--prior-art)
- [License](#license)

## What it does

Discord Quests pay **orbs** — redeemable in the Orbs Shop for Nitro credits,
avatar decorations, profile effects and more. A typical campaign asks you to
*play a game for 15 minutes*; the reward is often 700 orbs. You don't actually
have to play — or even install — the game:

- **Whole-tab sweeps.** `run` takes every supported, unfinished, orb-paying,
  un-expired quest in your tab and farms them in parallel.
- **Enrolment drip.** Quests you haven't accepted get enrolled for you
  (desktop location), paced through Discord's rate buckets — one per open
  slot, or in bulk with `enrol`.
- **Detection spoofing.** Each game quest gets a realistic fake install:
  renamed copies of trusted, already-signed system executables plus a Steam
  `appmanifest` / Epic `LauncherInstalled.dat` entry where the quest's
  detection needs one.
- **A headless lane that always works.** When the client-side detection never
  binds (the common case), quests flip to server-side heartbeats automatically
  — and the server counts those **1:1 with wall time**. `--now` skips the
  fake-install machinery entirely and starts beating within seconds.
- **Live session control.** Every `--now`/relay session is steerable while it
  runs: stop, pause, resume, skip, switch to another quest, status — from the
  same terminal or any other window.
- **Verified serial mode.** `relay.py` farms one quest at a time and *proves
  the percentage is climbing* (a 3-beat check) before committing 15 minutes
  to it.
- **Claims & cleanup.** API claims with hCaptcha detection, an in-app
  click-pass ledger when the API bounces, and automatic removal of every fake
  process, manifest and staged folder.

## How it works

### 1 — Detection: what Discord checks

- **Layer 1, process list.** The desktop client scans running Windows
  processes for the game's expected executable name (e.g. `overwatch.exe`).
  It checks the *name*, nothing else.
- **Layer 2, distribution manifests.** Newer Steam quests also verify the game
  is "registered": Discord reads `<Steam>\steamapps\appmanifest_<appid>.acf`
  and expects the executable under `<Steam>\steamapps\common\<installdir>\`.
  Epic-store games are verified through Epic's own install manifest,
  `C:\ProgramData\Epic\UnrealEngineLauncher\LauncherInstalled.dat`.

The tool builds exactly those artifacts — renamed copies of AV-trusted,
Microsoft/PSF-signed executables (no compiling, no fresh hashes by default) —
and stages realistic manifests around them. Verified live: a Fortnite quest
went from frozen 0 % to *"Playing Fortnite"* + climbing progress the moment
the manifest entry and install layout existed.

### 2 — Counting: what fills the rings

- **Client-side counting.** With a detectable fake running, the untouched
  Discord client reports play time itself. It binds for real games and for at
  least one fake (after a client restart) — but fakes *rarely* bind, so the
  tool never depends on it.
- **Server-side counting.** `POST /quests/{id}/heartbeat` every ~30 s. The
  server credits **real elapsed time between consecutive beats, 1:1 with wall
  time**, for as long as the session is alive. A 15-minute quest takes 15 real
  minutes, seven in parallel, no interference. Videos ride the same idea with
  `video-progress` watch timestamps every ~8 s.
- **Session residue & the terminal beat.** After the last beat, the server
  keeps crediting for a minute or two (the ring drifts on its own); a
  **terminal beat** closes the session instantly. That is what `stop` and
  Ctrl+C send — the ring freezes at the banked value, and every parked quest
  resumes exactly where it stopped.

### 3 — The rate economy (measured, not guessed)

Two routes, two buckets:

| Route | Calls | Behaviour |
| --- | --- | --- |
| **Scarce** | `list`, enrol, claim | Refills slowly — roughly **one successful call per hour** per account; every success re-arms a ~55-minute `Retry-After`; bursts exhaust the allowance and clamp it. The tool schedules these as *slots*, polls only when a slot is open, and never sleeps inside the beat loop. |
| **Fast** | `heartbeat`, `video-progress` | Plentiful, client-like 30 s / 8 s cadence. All the *playing* happens here, at full speed, independent of the scarce bucket. |

Consequences baked into the design: enrolments drip one per open slot (or
`enrol` in bulk with fresh server verdicts per attempt — slots can spring open
earlier than advertised); every successful `/quests/@me` is cached so menus
and sweeps survive clamped windows; and a 429 *defers* instead of parking.

### 4 — A run, end to end

```mermaid
flowchart TD
    A[run / pick --now / relay.py] --> B{live tab or cached tab}
    B --> C[filters: claimed · expired · non-orb]
    C --> D[enrol drip — one per scarce slot]
    D --> E{lane per quest}
    E -->|classic| F[fake install: Steam acf / Epic dat / renamed exe]
    E -->|--now| G[server-side heartbeats, ~30 s]
    E -->|video| H[watch-time beats, ~8 s]
    F --> I[2-minute client window]
    I -->|no movement| G
    G --> J[100 % — terminal beat, banked]
    H --> J
    J --> K[claim: API → hCaptcha? → in-app click-pass]
    K --> L[cleanup: fakes, manifests, folders]
```

## Quick start

```powershell
cd C:\path\to\orb-farmer
python questfarmer.py token      # one-time: paste your Discord user token
python questfarmer.py list       # see your quests + progress
python questfarmer.py run        # accept → stage → beat → claim → clean
```

Requirements: Windows, Python 3.9+ (3.12 and 3.15 verified), **Discord desktop
app running** for the client-side lane (the `--now` lane needs nothing but the
token). Steam/Epic installed is a bonus, not a requirement. No third-party
packages, ever.

### Double-clicking

Double-click **`OrbFarmer.cmd`** in the folder: it opens a real console in the
right directory and keeps the window open afterwards, so nothing vanishes —
menus, errors and the `press Enter to close…` line included. Double-clicking
`questfarmer.py` itself also works (the menu appears), but its window closes
the moment the script exits, errors and all; the .cmd is the survivor-proof
door. Menu option **9** = *pick quests — beat NOW* (the `--now` lane), option
**10** = *pick — server-side beats* (classic pipeline, no staging, no 2-minute
wait — the `pick --server` form). The
classic staging lane writes into the Steam/Epic folders, which sometimes want
an admin terminal — when it can't, the run says so and rides server-side beats
instead (which need no staging at all).

### A typical evening

```text
python questfarmer.py pick --now
  → menu: 11 selectable — 56 claimed, 18 expired skipped
  → select> 3                      # type numbers, ids, or names
  → relay: 'Be the Detective' seeded at 0s / 900s
  → relay: 'Be the Detective' climbing OK (0s -> 60s over 3 beats)
  → ... every two minutes:  23.4%  210s/900s  left 11.5m
  → relay: 'Be the Detective' COMPLETE — press Claim Reward in Discord
```

## Commands

| Command | What it does |
| --- | --- |
| `python questfarmer.py` | interactive menu (options 1–9) |
| `OrbFarmer.cmd [args…]` | double-click launcher — console stays open; args pass through |
| `token` | save & verify your Discord user token |
| `list [--json]` | the quest tab with progress bars |
| `run` | the full sweep: filters → enrol drip → stage → beat → claim → clean |
| `run --quest <id>` | single quest by id (repeatable) |
| `run --now` | sweep with the headless beats-now lane (no staging, no waits) |
| `run --server` / `pick --server` | server-side beats first — skip fake staging and the 2-minute client window; enrol drip, claims and cleanup unchanged |
| `run --game "Name"` / `--minutes N` | token-less fake-a-game mode |
| `run --steam / --no-steam` | force manifest mode / plain process mode |
| `run` / `pick --all-rewards` | include non-orb quests the auto-run filter would skip |
| `run --preview` | dry run: per-quest plan (lane, enrol drip, claims) — stages/beats/enrols/claims nothing |
| `doctor` | offline health check: Python, config defaults, token, cache age, staged fakes, Discord process |
| `config show` / `config sync` | effective config / add missing default keys (backs up `config.json.bak`) |
| `selftest` | offline parser self-tests — no network or API calls |
| `run --no-claim / --no-clean / --linger N` | manual claims / keep fakes / real-session tail |
| `pick` | interactive picker: numbered list — type numbers/ids, then it runs them |
| `pick --now` | the picker on the beats-now lane, with full session control |
| `enrol` (`enroll`) | bulk-enrol every un-enrolled supported quest (`--orbs-only`, `--attempts N`) |
| `claim` | claim all finished quests |
| `status` | running fakes + live quest progress |
| `clean [--all]` | remove orphaned / all fake games and staged files |
| `ctl <cmd> [arg]` | steer a live session from any window (see below) |
| `python relay.py [--preview]` | serial verified relay over the live tab |
| `python monitor_quest.py <id>` | watch one quest (poll + report + claim) |
| `python watchdog.py` | the single-game example this tool grew from |

## Session control

A `--now` / relay session is controllable while it beats — typed lines in the
same terminal, or `python questfarmer.py ctl …` from any window. Commands take
effect within ~2 s:

| Command | Meaning |
| --- | --- |
| `s` / `ctl stop` | freeze now: terminal beat closes the session, the ring stops instantly, the quest stays parked |
| `p` / `ctl pause` | hold the beats without closing (the ring may drift ~1–2 min on session residue) |
| `r` / `ctl resume` | resume the parked quest from its banked seconds |
| `n` / `ctl skip` | bank what's done, move to the next queued quest |
| `3`, `stalzone`, `switch 3` | side trip: run that quest now, then return to where you were |
| `st` / `ctl status` | live % + queue position (works from any window) |
| `l` / `ctl list` | the queue |
| `q` / `ctl quit` | close the session (terminal beat) and exit |

Ctrl+C does the same as `q`. Every stop banks progress server-side — a parked
quest resumes exactly where it stopped; nothing is ever wasted.

## Configuration — `config.json`

Created on first run from the defaults below (`config.example.json` in the
repo); everything has a sane default.

| Key | Default | Meaning |
| --- | --- | --- |
| `token_file` | `farmed/token.txt` | where the token lives |
| `default_minutes` | `15` | duration for token-less runs |
| `poll_seconds` | `600` | progress-poll cadence (each poll is a scarce-route call — keep it slow) |
| `orbs_only` | `true` | auto-run paths (menu 2, `run`, `pick a`, `--now`, relay) farm only orb-reward quests; explicit numbered/id picks run what you chose |
| `api_claims` | `false` | claim via API? Off = completed quests go to the in-app click-pass (API claims bounce hCaptcha for most accounts) |
| `auto_claim` | `true` | claim rewards automatically when enabled |
| `auto_delete` | `true` | remove fake games + staged files after a run |
| `linger_minutes` | `0` | keep fakes running past completion |
| `fallback_after_seconds` | `120` | client-side idle time before a fake flips to server-side beats |
| `server_first` | `false` | start server-side beats immediately for play quests — the permanent form of `--server` (no staging, no client window) |
| `steam_mode` | `auto` | `auto` (manifest when the game has a Steam SKU), `always`, `never` |
| `steam_path` | `null` | override Steam directory detection |
| `epic_root` | `null` | override the Epic library root |
| `base_exe` | `auto` | fake-exe base strategy (see anti-virus section) |
| `locale` / `timezone` | `null` | override API identity headers |

## Quest types covered

| Type | Status |
| --- | --- |
| `PLAY_ON_DESKTOP` (play X minutes) | full support — fake process, or `--now` headless beats (1:1) |
| `WATCH_VIDEO` / `_ON_MOBILE` | full support — headless watch-time beats |
| `PLAY_ACTIVITY`, `ACHIEVEMENT_IN_ACTIVITY` | skipped (need a live stream key / linked game account — "Discord Says") |
| Console variants (`PLAY_ON_XBOX` / `PLAY_ON_PLAYSTATION`) | listed in `pick`'s footer with the reason — the server 403s desktop heartbeats on console arms, so only console play moves them |
| `STREAM_ON_DESKTOP` | skipped (needs a real client stream) |

## Anti-virus friendliness

The fake game is a copy of an executable your AV already trusts, renamed:

1. `cmd.exe` (Microsoft-signed) kept alive by `ping -t` — **default**
2. `pythonw.exe` + its DLLs (PSF-signed), idling via `-c time.sleep(...)`
3. a tiny C# sleeper compiled by Windows' own `csc.exe` — *fresh hash, some
   AVs flag it once*; opt-in via `"base_exe": "compile"`
4. `notepad.exe` — last resort

The `--now` lane stages nothing at all, so an AV-sensitive machine can farm
without a single new file. Everything the classic lane creates is removed at
wrap (`auto_delete`), manifests and folders included.

## Verified numbers

Measured live across a full farming night (70+ quests touched):

- **1:1 counting** — server-side heartbeats credit real elapsed time between
  consecutive beats; a 900 s quest completes in ~15 real minutes, seven
  parallel sessions included.
- **Serial relay, 7-for-7** — seven consecutive 15-minute quests, each
  verified climbing over its first 3 beats, zero flat rings, zero errors.
- **Scarce route** — ~1 successful call/hour; every success re-arms ~55 min;
  bursts clamp it. Fresh-process calls can still slip through early.
- **Claim ledger** — 50+ quests claimed across the night; API claims bounce
  hCaptcha for this account, the in-app button claims everything.
- **Detection** — Epic manifest + install layout bound a Fortnite quest live;
  Steam multi-SKU staging resolved five games in one sweep.

## Troubleshooting

- **Progress isn't moving** → restart the Discord desktop app once (its game
  detection caches the process scan), then re-run. Keep Discord open the whole
  time; it's the thing doing the client-side counting.
- **Ring sits at 0 % for 2 minutes** → expected on the classic lane: fakes
  rarely bind the client scanner, and the tool flips them to server-side
  heartbeats on its own at `fallback_after_seconds`. To skip the window
  entirely — beats counting from the first second — use `--server`, menu
  option **10**, or set `"server_first": true`.
- **Terminal quiet for ~50 minutes** → the scarce route is between slots.
  Not a freeze; beats keep the rings climbing regardless. `--now` avoids the
  whole queue by never touching the scarce route while beating.
- **`needs enrolment first (HTTP 429 …)`** → the enrol bucket is clamped.
  Accept the quest in Discord (one tap), run `enrol`, or re-run when a slot
  opens — slots can spring open earlier than the `Retry-After` suggests.
- **Claim rejected / "captcha required"** → normal: API claims bounce an
  hCaptcha for most accounts. Press **Claim Reward** in Discord instead — the
  app renders the puzzle (the in-app button is the proven door).
- **Staging failed (access denied)** → the Steam/Epic folders want an admin
  terminal; the run falls back to server-side beats automatically, which need
  no staging.
- **Quest targets a demo** → demos have their own Steam AppID; search the
  demo's exact name (e.g. `"Toxic Commando Demo"`), not the full game.
- **Steam shows a phantom download** → harmless: the fake manifest says
  "installed, update required". Cleanup deletes it.
- **Daily cap** → ages 13–17 get 3 quests/day; `run` tells you when enrolment
  unblocks.
- **Double-click window vanished** → use `OrbFarmer.cmd` (it pauses at the
  end); the .py association closes with the process, errors included.
- **Token revoked** → it leaked somewhere public or ran from two IPs; grab a
  fresh one with `token`.

## Privacy & security

- The token is a **user** token — it *is* your account session. It lives in
  `farmed/token.txt` (git-ignored), is masked in logs, and never leaves the
  machine except as the `Authorization` header to `discord.com`.
- Everything runs locally: stdlib only, no third-party packages, no telemetry,
  no build step. Caches (`farmed/cache/`) hold Discord's public game database
  and your own quest tab — nothing else.
- Automating with a user token is technically selfbot territory; this tool
  keeps things client-like on purpose: real-time pacing, client-shaped headers
  and fingerprint, one session at a time, and a scarce route that respects
  Discord's buckets instead of fighting them.

## Project layout

```text
questfarmer.py    the CLI: run / pick / enrol / list / claim / status / clean /
                  token / ctl + the interactive menu
relay.py          serial session driver + controller (verified beats)
control.py        live command protocol: file channel, status file, parser
discord_api.py    REST client: two-route rate economy, token loading, caches
quests.py         quest parsing: task_config_v2, desktop arms, orbs, expiry
faker.py          fake-exe creation, launch, cleanup, state records
steam_mode.py     Steam appmanifest staging + metadata resolution
epic_mode.py      Epic LauncherInstalled.dat staging
monitor_quest.py  single-quest watcher (poll + report + claim)
watchdog.py       the single-game example this tool grew from
util.py           logging, colours, paths, token masking
OrbFarmer.cmd     double-click launcher (console stays open)
config.example.json
README.md / LICENSE
farmed/           runtime data (git-ignored): token, logs, state, caches
```

## Credits / prior art

Detection reversed-engineered by the community: `strykey/orbshacker`,
`Jeardey/discord-fake-game-launcher`, `markterence/discord-quest-completer`,
`nyxxbit/discord-quest-completer` (Orion), `KashikoKanda/discord-quest-auto`,
`saintordevil/questCompleter`, and the `discord-userdoccers` quest docs.
This tool re-implements the idea from scratch for Windows + Python, stdlib only.

## License

MIT — see [LICENSE](LICENSE). Copyright (c) 2026 1delayyy.
