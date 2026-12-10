"""Application configuration, notification toggle schema, and Windows startup helpers."""

from __future__ import annotations

import os
import sys
import winreg
from pathlib import Path
from typing import Any

APP_NAME = "FootyNotification"
APP_DISPLAY_NAME = "Footy & Live Score Notifier"
AUMID = "FootyNotification.LiveScores"

BASE_DIR = Path(__file__).resolve().parent.parent
ASSETS_DIR = BASE_DIR / "assets"
DATA_DIR = BASE_DIR / "data"
DB_PATH = DATA_DIR / "state.db"
LOG_PATH = DATA_DIR / "app.log"
ICON_ICO_PATH = ASSETS_DIR / "app.ico"
ICON_PNG_PATH = ASSETS_DIR / "app.png"

RUN_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
AUMID_REG_PATH = rf"Software\Classes\AppUserModelId\{AUMID}"

# Every individual event toggle requested by the user.
# Each toggle can be set globally and overridden per followed team/league/match.
NOTIFY_TOGGLE_META: list[dict[str, Any]] = [
    # Football
    {"key": "fb_pre_kickoff", "sport": "football", "label": "15-Min Pre-Kickoff", "desc": "Reminder 15 minutes before match kick-off", "default": True, "sound": "soft_ping"},
    {"key": "fb_lineups", "sport": "football", "label": "Lineups Announced", "desc": "Pre-match starting XI", "default": True, "sound": "soft_ping"},
    {"key": "fb_kickoff", "sport": "football", "label": "Kick-off", "desc": "1st half & 2nd half start", "default": True, "sound": "whistle_kickoff"},
    {"key": "fb_goals", "sport": "football", "label": "Goals", "desc": "Goalscorer, assist, minute & scoreline", "default": True, "sound": "goal_anthem"},
    {"key": "fb_var_disallowed", "sport": "football", "label": "VAR / Disallowed Goal", "desc": "Goal disallowed, overturned or VAR check", "default": True, "sound": "var_disallowed"},
    {"key": "fb_missed_penalties", "sport": "football", "label": "Missed Penalties", "desc": "Saved or missed penalty kicks", "default": True, "sound": "var_disallowed"},
    {"key": "fb_yellow_cards", "sport": "football", "label": "Yellow Cards", "desc": "Bookings (off by default to reduce noise)", "default": False, "sound": "soft_ping"},
    {"key": "fb_red_cards", "sport": "football", "label": "Red Cards", "desc": "2nd yellow & straight red cards", "default": True, "sound": "red_card_buzzer"},
    {"key": "fb_half_time", "sport": "football", "label": "Half-Time", "desc": "Half-time whistle with scoreline", "default": True, "sound": "whistle_kickoff"},
    {"key": "fb_extra_time_penalties", "sport": "football", "label": "Extra Time & Penalties", "desc": "ET start/end, shootout kicks & final shootout score", "default": True, "sound": "win_notify"},
    {"key": "fb_full_time", "sport": "football", "label": "Full-Time / Result", "desc": "Final whistle with scoreline & scorers summary", "default": True, "sound": "triple_chime"},
    # Cricket
    {"key": "cr_toss_xi", "sport": "cricket", "label": "Toss & Playing XI", "desc": "Toss decision & playing XIs", "default": True, "sound": "soft_ping"},
    {"key": "cr_start", "sport": "cricket", "label": "Match Start / 1st Ball", "desc": "Play begins", "default": True, "sound": "win_notify"},
    {"key": "cr_wickets", "sport": "cricket", "label": "Wickets", "desc": "Batter out, runs, bowler/dismissal, over & score", "default": True, "sound": "wicket_strike"},
    {"key": "cr_milestones", "sport": "cricket", "label": "50 & 100 Milestones", "desc": "Batter half-century & century alerts", "default": True, "sound": "milestone_fanfare"},
    {"key": "cr_boundaries", "sport": "cricket", "label": "Boundaries (4s & 6s)", "desc": "Fours & sixes (off by default)", "default": False, "sound": "soft_ping"},
    {"key": "cr_innings_break", "sport": "cricket", "label": "Innings Break / Target", "desc": "1st innings total & exact target required", "default": True, "sound": "win_notify"},
    {"key": "cr_session_breaks", "sport": "cricket", "label": "Session Breaks (Lunch / Tea / Stumps)", "desc": "Lunch, Tea, Dinner & Stumps breaks in Test/multi-day matches", "default": True, "sound": "soft_ping"},
    {"key": "cr_rain_delay", "sport": "cricket", "label": "Rain Delay / Resumed", "desc": "Interruptions & play resumption", "default": True, "sound": "win_msg"},
    {"key": "cr_result", "sport": "cricket", "label": "Match Result", "desc": "Winner, margin & scorecard summary", "default": True, "sound": "triple_chime"},
    # F1 / Other Sports & Digest
    {"key": "other_session_start", "sport": "other", "label": "Session / Race Start", "desc": "F1 Qualifying, Sprint, Race & other sport starts", "default": True, "sound": "win_notify"},
    {"key": "other_final_result", "sport": "other", "label": "Final Classification / Result", "desc": "Podium & final result", "default": True, "sound": "triple_chime"},
    {"key": "digest_enabled", "sport": "other", "label": "Morning Matchday Digest", "desc": "Once-daily summary of your matches today", "default": True, "sound": "soft_ping"},
]

DEFAULT_NOTIFY_PREFS: dict[str, bool] = {
    item["key"]: bool(item["default"]) for item in NOTIFY_TOGGLE_META
}

DEFAULT_EVENT_SOUNDS: dict[str, str] = {
    item["key"]: str(item.get("sound") or "win_default") for item in NOTIFY_TOGGLE_META
}

VALID_PROVIDERS = ("sofascore", "fotmob", "espn")
VALID_PROVIDER_MODES = ("auto", "sofascore", "fotmob", "espn")
DEFAULT_PROVIDER_PRIORITY: list[str] = ["fotmob", "espn", "sofascore"]

DEFAULT_SETTINGS: dict[str, Any] = {
    "poll_interval_sec": 4,        # 3..120 seconds during live matches
    "provider_mode": "auto",       # "auto" (failover by priority) | "sofascore" | "fotmob" | "espn"
    "provider_priority": list(DEFAULT_PROVIDER_PRIORITY),
    "sound_enabled": True,
    "sound_volume": 40,            # 5..100 percent volume for notification sounds
    "digest_hour": 9,              # 0..23 local hour for daily matchday digest
    "mute_until": 0,               # 0 = active, -1 = indefinite mute, >0 = epoch timestamp
    "notify_prefs": dict(DEFAULT_NOTIFY_PREFS),
    "event_sounds": dict(DEFAULT_EVENT_SOUNDS),
}


def ensure_dirs() -> None:
    """Create required runtime directories on D:."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    ASSETS_DIR.mkdir(parents=True, exist_ok=True)


def register_aumid() -> None:
    """Register a custom Windows AppUserModelId in HKCU so toasts show our app name & icon."""
    try:
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, AUMID_REG_PATH) as key:
            winreg.SetValueEx(key, "DisplayName", 0, winreg.REG_SZ, APP_DISPLAY_NAME)
            if ICON_PNG_PATH.exists():
                winreg.SetValueEx(key, "IconUri", 0, winreg.REG_SZ, str(ICON_PNG_PATH))
    except OSError:
        pass


def get_startup_command() -> str:
    """Return the windowless command used to auto-start on Windows login."""
    exe_launcher = BASE_DIR / "FootyNotifier.exe"
    if exe_launcher.exists():
        return f'"{exe_launcher}" --tray'
    python_exe = Path(sys.executable)
    pythonw = python_exe.with_name("pythonw.exe")
    exe = pythonw if pythonw.exists() else python_exe
    return f'"{exe}" -m app.main'


def is_auto_start_enabled() -> bool:
    """Check whether HKCU Run registry key exists for this app."""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_REG_PATH, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, APP_NAME)
            return bool(val)
    except OSError:
        return False


def set_auto_start(enabled: bool) -> bool:
    """Enable or disable auto-start on Windows boot (HKCU Run, no admin required)."""
    try:
        if enabled:
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_REG_PATH) as key:
                winreg.SetValueEx(key, APP_NAME, 0, winreg.REG_SZ, get_startup_command())
        else:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_REG_PATH, 0, winreg.KEY_SET_VALUE) as key:
                try:
                    winreg.DeleteValue(key, APP_NAME)
                except FileNotFoundError:
                    pass
        return True
    except OSError:
        return False


def sanitize_settings(raw: dict[str, Any]) -> dict[str, Any]:
    """Normalize and validate user settings dict."""
    raw_mode = str(raw.get("provider_mode", DEFAULT_SETTINGS["provider_mode"]) or "auto").lower()
    mode = raw_mode if raw_mode in VALID_PROVIDER_MODES else "auto"

    raw_prio = raw.get("provider_priority")
    prio: list[str] = []
    if isinstance(raw_prio, list):
        for p in raw_prio:
            ps = str(p).lower().strip()
            if ps in VALID_PROVIDERS and ps not in prio:
                prio.append(ps)
    for p in DEFAULT_PROVIDER_PRIORITY:
        if p not in prio:
            prio.append(p)

    merged = {
        "poll_interval_sec": raw.get("poll_interval_sec", DEFAULT_SETTINGS["poll_interval_sec"]),
        "provider_mode": mode,
        "provider_priority": prio,
        "sound_enabled": bool(raw.get("sound_enabled", DEFAULT_SETTINGS["sound_enabled"])),
        "sound_volume": raw.get("sound_volume", DEFAULT_SETTINGS["sound_volume"]),
        "digest_hour": raw.get("digest_hour", DEFAULT_SETTINGS["digest_hour"]),
        "mute_until": int(raw.get("mute_until", 0) or 0),
        "notify_prefs": dict(DEFAULT_NOTIFY_PREFS),
        "event_sounds": dict(DEFAULT_EVENT_SOUNDS),
    }
    try:
        interval = int(merged["poll_interval_sec"])
    except (TypeError, ValueError):
        interval = 5
    merged["poll_interval_sec"] = max(3, min(120, interval))

    try:
        vol = int(merged["sound_volume"])
    except (TypeError, ValueError):
        vol = 40
    merged["sound_volume"] = max(5, min(100, vol))

    try:
        dhour = int(merged["digest_hour"])
    except (TypeError, ValueError):
        dhour = 9
    merged["digest_hour"] = max(0, min(23, dhour))

    raw_prefs = raw.get("notify_prefs") or {}
    if isinstance(raw_prefs, dict):
        for k in DEFAULT_NOTIFY_PREFS:
            if k in raw_prefs:
                merged["notify_prefs"][k] = bool(raw_prefs[k])

    raw_sounds = raw.get("event_sounds") or {}
    if isinstance(raw_sounds, dict):
        for k in DEFAULT_EVENT_SOUNDS:
            if k in raw_sounds and isinstance(raw_sounds[k], str) and raw_sounds[k]:
                merged["event_sounds"][k] = raw_sounds[k]
    return merged
