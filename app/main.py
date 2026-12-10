"""Main entrypoint wiring single-instance mutex, tray, smart scheduler, and on-demand Web UI."""

from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
import logging
from logging.handlers import RotatingFileHandler
import os
import threading
import time

from app.config import LOG_PATH, ensure_dirs, is_auto_start_enabled, set_auto_start
from app.icons import ensure_icons
from app.logos import LogoManager
from app.notifier import WindowsToastNotifier
from app.providers.cricbuzz import CricbuzzProvider
from app.providers.espn import ESPNFallbackProvider
from app.providers.fotmob import FotMobProvider
from app.providers.sofascore import SofascoreProvider
from app.scheduler import SmartScheduler
from app.sounds import ensure_sounds
from app.storage import Storage
from app.tray import TrayIcon
from app.web_ui.server import WebUIServer

ERROR_ALREADY_EXISTS = 183
EVENT_MODIFY_STATE = 0x0002
INFINITE = 0xFFFFFFFF
OPEN_UI_EVENT_NAME = "Local\\FootyNotificationOpenUIEvent"


def _setup_logging() -> None:
    ensure_dirs()
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    fh = RotatingFileHandler(str(LOG_PATH), maxBytes=512 * 1024, backupCount=2, encoding="utf-8")
    fh.setFormatter(fmt)
    root.addHandler(fh)


_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_k32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
_k32.CreateMutexW.restype = wintypes.HANDLE
_k32.OpenEventW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
_k32.OpenEventW.restype = wintypes.HANDLE
_k32.CreateEventW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
_k32.CreateEventW.restype = wintypes.HANDLE
_k32.SetEvent.argtypes = [wintypes.HANDLE]
_k32.SetEvent.restype = wintypes.BOOL
_k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
_k32.WaitForSingleObject.restype = wintypes.DWORD
_k32.CloseHandle.argtypes = [wintypes.HANDLE]
_k32.CloseHandle.restype = wintypes.BOOL


def _acquire_single_instance_mutex() -> int | None:
    handle = _k32.CreateMutexW(None, False, "Local\\FootyNotificationLiveScoresMutex")
    if not handle:
        return None
    if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
        _k32.CloseHandle(handle)
        return None
    return int(handle)


def _signal_existing_open_ui() -> None:
    evt = _k32.OpenEventW(EVENT_MODIFY_STATE, False, OPEN_UI_EVENT_NAME)
    if evt:
        _k32.SetEvent(evt)
        _k32.CloseHandle(evt)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Footy & Live Score Notifier (Sofascore)")
    parser.add_argument("--open-ui", action="store_true", help="Open local control center immediately on launch")
    parser.add_argument("--tray", action="store_true", help="Start quietly in tray (no browser popup)")
    args = parser.parse_args(argv)

    mutex = _acquire_single_instance_mutex()
    if mutex is None:
        if not args.tray:
            _signal_existing_open_ui()
        return 0

    _setup_logging()
    ensure_icons()
    ensure_sounds()
    log = logging.getLogger("app.main")
    log.info("Starting Footy & Live Score Notifier (Sofascore)...")

    storage = Storage()
    notifier = WindowsToastNotifier()
    sofascore = SofascoreProvider(storage=storage)
    espn = ESPNFallbackProvider()
    fotmob = FotMobProvider(storage=storage)
    cricbuzz = CricbuzzProvider(storage=storage)
    logo_manager = LogoManager(sofascore)

    tray_ref: list[TrayIcon] = []

    def on_status_change(status_text: str) -> None:
        if tray_ref:
            tray_ref[0].set_tooltip(status_text)

    scheduler = SmartScheduler(
        storage=storage,
        notifier=notifier,
        sofascore=sofascore,
        on_status_change=on_status_change,
        logo_manager=logo_manager,
        espn=espn,
        fotmob=fotmob,
        cricbuzz=cricbuzz,
    )

    def refresh_tray_tooltip() -> None:
        snap = scheduler.get_status_snapshot()
        if tray_ref:
            tray_ref[0].set_tooltip(snap["status_text"])

    web_ui = WebUIServer(
        storage=storage,
        scheduler=scheduler,
        notifier=notifier,
        sofascore=sofascore,
        fotmob=fotmob,
        cricbuzz=cricbuzz,
        on_tray_update=refresh_tray_tooltip,
    )

    # Named Win32 event so re-launching FootyNotifier.exe opens the UI cleanly
    open_ui_evt = _k32.CreateEventW(None, False, False, OPEN_UI_EVENT_NAME)
    stop_evt_wait = threading.Event()

    def _watch_open_ui_signal() -> None:
        while not stop_evt_wait.is_set() and open_ui_evt:
            res = _k32.WaitForSingleObject(open_ui_evt, 2000)
            if res == 0 and not stop_evt_wait.is_set():
                web_ui.open_in_browser()

    if open_ui_evt:
        threading.Thread(target=_watch_open_ui_signal, name="OpenUISignalWatcher", daemon=True).start()

    def get_tray_state() -> dict:
        settings = storage.get_settings()
        mu = int(settings.get("mute_until", 0) or 0)
        muted = mu == -1 or (mu > 0 and time.time() < mu)
        snap = scheduler.get_status_snapshot()
        return {
            "status_text": snap["status_text"],
            "is_muted": muted,
            "mute_until": mu,
            "auto_start": is_auto_start_enabled(),
            "provider_mode": settings.get("provider_mode", "auto"),
            "provider_priority": settings.get("provider_priority", ["fotmob", "espn", "sofascore"]),
            "live_matches": snap["live_matches"],
            "ended_matches": snap["ended_matches"],
            "upcoming_matches": snap["upcoming_matches"],
        }

    def on_set_provider_mode(mode: str) -> None:
        storage.update_settings({"provider_mode": mode})
        scheduler.trigger_refresh(resync_schedule=True, reset_backoff=True)
        refresh_tray_tooltip()

    def on_set_mute(minutes: int) -> None:
        if minutes == 0:
            mute_until = 0
        elif minutes == -1:
            mute_until = -1
        else:
            mute_until = int(time.time()) + minutes * 60
        storage.update_settings({"mute_until": mute_until})

    def on_toggle_autostart() -> None:
        set_auto_start(not is_auto_start_enabled())

    def on_exit() -> None:
        log.info("Shutting down...")
        stop_evt_wait.set()
        if tray_ref:
            tray_ref[0].stop()
        web_ui.stop()
        scheduler.stop()
        storage.close()
        os._exit(0)

    tray = TrayIcon(
        get_state=get_tray_state,
        on_manage=web_ui.open_in_browser,
        on_refresh=lambda: scheduler.trigger_refresh(resync_schedule=True, reset_backoff=True),
        on_set_mute=on_set_mute,
        on_toggle_autostart=on_toggle_autostart,
        on_exit=on_exit,
        build_match_bitmap=logo_manager.build_match_hbitmap,
        on_set_provider_mode=on_set_provider_mode,
    )
    tray_ref.append(tray)

    scheduler.start()
    if args.open_ui:
        web_ui.open_in_browser()

    try:
        tray.run_blocking()
    finally:
        stop_evt_wait.set()
        web_ui.stop()
        scheduler.stop()
        storage.close()
        if open_ui_evt:
            _k32.CloseHandle(open_ui_evt)
        _k32.CloseHandle(mutex)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
