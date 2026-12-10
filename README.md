# Footy & Live Score Notifier

An ultra-lightweight **Windows 11 desktop live-score notification app** built with Python 3.12, pure Win32 `ctypes` system tray + Toast XML notifications, SQLite persistence, and an on-demand local Web Control Center. Works silently in the background even when Chrome is completely closed.

---

## Features

- **Low Footprint & Native Windows 11 Integration:**
  - Runs as a native Win32 System Tray app (no Electron, no Chromium/Playwright overhead).
  - Live tray menu sections for **`LIVE NOW`**, **`STUMPS / ENDED TODAY`**, and **`UPCOMING MATCHES`** with cached team badges/logos and click-to-open match links.
  - Native Windows 11 Toast notifications with team scorelines, minutes/overs, scorer/wicket updates, and selectable/custom WAV notification sounds.
  - On-demand local Web UI (`http://127.0.0.1:<ephemeral-port>`) that launches only when you open **Manage Teams & Settings...** and shuts down automatically when closed.

- **Multi-Sport & Targeted Provider Routing:**
  - **Football (FotMob primary + ESPN failover):** Fast live score/goal polling (`_next/data` JSON with stale-CDN regression guard), goal-then-scorer in-place toast updates, VAR/disallowed goals, missed penalties, red cards, HT/FT, ET, and penalty shootouts.
  - **Cricket (Cricbuzz + Dynamic ICC WTC):** 1,000+ team & series search, direct Cricbuzz URL import, Toss/XI, Wickets, 50/100 milestones, Lunch/Tea/Dinner/Stumps session break alerts, Innings Break & Target, Rain Delay, Match Result, and automatic **ICC World Test Championship** cycle fixture detection.
  - **Per-Follow Sofascore Routing (Women / Reserves / F1):** Follow Women's, Reserve, or Motorsport/F1 teams via Sofascore (`curl_cffi` TLS impersonation) independently without hitting Sofascore for teams already covered by FotMob or Cricbuzz.

- **Total Notification Control & Persistence:**
  - Global ON/OFF toggles + per-team / per-league / per-match notification overrides stored in SQLite (`data/state.db`).
  - Built-in WAV sound effects with live audio preview, volume slider, custom `.wav` upload, 15-minute pre-kickoff reminders, morning matchday digest, quick mute, and Windows boot auto-start.

---

## Quick Start (Windows 10 / 11)

### 1. Prerequisites
- **Windows 10 or Windows 11** (64-bit)
- **[`uv`](https://docs.astral.sh/uv/)** (recommended — installs Python 3.12 and dependencies automatically) or Python 3.12

Install `uv` in PowerShell if you don't have it:
```powershell
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
```

### 2. Clone & Install Dependencies
```powershell
git clone https://github.com/himadrigoswami2606-coder/Footy-Notification.git
cd Footy-Notification
uv sync
```

### 3. Run the App
Double-click **`FootyNotifier.exe`** (or **`launch.bat`** / **`launch_and_open_ui.vbs`**), or run from PowerShell:
```powershell
.\FootyNotifier.exe --open-ui
```
1. Right-click the green tray icon → **Manage Teams & Settings...**
2. Use **Search & Follows** (or paste any FotMob, Cricbuzz, or Sofascore team/league/match URL) to add your teams.
3. Customize alert types, sounds, and volumes in **Preferences (Total Settings)**.

---

## Project Structure

```text
├── app/
│   ├── main.py              # Single-instance entry point, tray + scheduler + Web UI lifecycle
│   ├── config.py            # Toggle schema, provider priorities, HKCU startup & AUMID registration
│   ├── storage.py           # SQLite persistence (settings, follows, overrides, seen_events, snapshots)
│   ├── scheduler.py         # Adaptive polling, cross-provider deduplication, targeted Sofascore routing
│   ├── events.py            # Football, Cricket (Cricbuzz & Sofascore), and F1/other event diffing
│   ├── notifier.py          # Windows Toast XML notifications + WinMM audio playback
│   ├── sounds.py            # Built-in synthesized WAV alert pack & custom sound management
│   ├── logos.py             # Compact PNG/BMP team logo cache + tray HBITMAP strip renderer
│   ├── tray.py              # Pure Win32 ctypes System Tray icon & dynamic popup menu
│   ├── providers/
│   │   ├── fotmob.py        # Primary Football provider (keep-alive gzip + _next/data JSON)
│   │   ├── espn.py          # Football JSON fallback + team name normalization
│   │   ├── cricbuzz.py      # Cricket live/schedule provider + official WTC fixture detection
│   │   └── sofascore.py     # Multi-sport / F1 / Women & Reserves provider via curl_cffi
│   └── web_ui/
│       ├── server.py        # Localhost HTTP+JSON Control Center backend
│       └── index.html       # Live & Schedule, Search & Follows, and Total Settings UI
├── assets/                  # App icon (.ico/.png); sound packs are generated on first run
├── launcher/                # Native Win32 C launcher (FootyNotifier.exe source & resource)
├── tests/
│   └── test_core.py         # Unit test suite (storage, event diffing, routing, WTC, sounds)
├── launch.bat
├── launch_and_open_ui.vbs
└── pyproject.toml
```

---

## Running Tests

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

---

## Disclaimer

This project is intended for **personal and educational use**. It integrates with publicly accessible endpoints from FotMob, Cricbuzz, ESPN, and Sofascore; all team names, logos, and match data belong to their respective owners. Be respectful of rate limits and keep live polling intervals reasonable.

---

## License

Released under the [MIT License](LICENSE).
