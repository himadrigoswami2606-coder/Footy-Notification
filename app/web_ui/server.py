"""Ephemeral localhost HTTP server for managing Sofascore follows and granular notification settings."""

from __future__ import annotations

import base64
from dataclasses import asdict
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
from pathlib import Path
import re
import threading
import time
from typing import Any
from urllib.parse import parse_qs, urlparse
import webbrowser

from app.config import DEFAULT_EVENT_SOUNDS, NOTIFY_TOGGLE_META, is_auto_start_enabled, set_auto_start
from app.notifier import WindowsToastNotifier
from app.providers.base import SearchResult
from app.providers.cricbuzz import CricbuzzProvider
from app.providers.fotmob import FotMobProvider
from app.providers.sofascore import SofascoreProvider
from app.scheduler import SmartScheduler
from app.sounds import (
    delete_custom_sound,
    list_all_sounds,
    list_custom_sounds,
    play_sound_async,
    resolve_sound_file,
    save_custom_sound,
)
from app.storage import Storage

log = logging.getLogger(__name__)

INDEX_HTML_PATH = Path(__file__).resolve().parent / "index.html"
IDLE_TIMEOUT_SEC = 300  # Auto-shutdown 5 mins after last UI activity


class _FastHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def parse_sofascore_url(raw_url: str, sofascore: SofascoreProvider) -> SearchResult | None:
    """Resolve a pasted Sofascore URL into an official SearchResult via Sofascore API."""
    url = raw_url.strip()
    if not url:
        return None
    parsed = urlparse(url)
    host = (parsed.netloc or "").lower()
    path = parsed.path or ""

    if "sofascore.com" not in host:
        return None

    m_id = re.search(r"#id:(\d+)", url) or re.search(r"/event/(\d+)", path)
    if m_id:
        eid = m_id.group(1)
        ev = sofascore.fetch_single_match(eid)
        if ev:
            title = f"{ev.home_name} vs {ev.away_name}".strip() if ev.away_name else ev.home_name
            return SearchResult("sofascore", "match", eid, ev.sport, title, ev.slug, ev.league_name, url)

    m_team = re.search(r"/team/(?:([^/]+)/)?([^/]+)/(\d+)", path)
    if m_team:
        tid = m_team.group(3)
        info = sofascore.fetch_team_info(tid)
        if info:
            return info
        sport_slug = m_team.group(1) or "football"
        slug = m_team.group(2)
        return SearchResult("sofascore", "team", tid, sport_slug, slug.replace("-", " ").title(), slug, "Sofascore Team", url)

    m_tourn = re.search(r"/tournament/([^/]+)/[^/]+/([^/]+)/(\d+)", path)
    if m_tourn:
        lid = m_tourn.group(3)
        info = sofascore.fetch_league_info(lid)
        if info:
            return info
        sport_slug, slug = m_tourn.group(1), m_tourn.group(2)
        return SearchResult("sofascore", "league", lid, sport_slug, slug.replace("-", " ").title(), slug, "Sofascore League", url)

    return None


class WebUIServer:
    """Starts an ephemeral localhost HTTP server on demand and shuts it down when closed."""

    def __init__(
        self,
        storage: Storage,
        scheduler: SmartScheduler,
        notifier: WindowsToastNotifier,
        sofascore: SofascoreProvider,
        on_tray_update: Any = None,
        fotmob: FotMobProvider | None = None,
        cricbuzz: CricbuzzProvider | None = None,
    ) -> None:
        self.storage = storage
        self.scheduler = scheduler
        self.notifier = notifier
        self.sofascore = sofascore
        self.fotmob = fotmob or FotMobProvider(storage=storage)
        self.cricbuzz = cricbuzz or CricbuzzProvider(storage=storage)
        self.on_tray_update = on_tray_update

        self._lock = threading.RLock()
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._watchdog_thread: threading.Thread | None = None
        self._last_activity: float = 0.0
        self._port: int = 0

    def open_in_browser(self) -> None:
        url = self.ensure_running()
        webbrowser.open(url)

    def ensure_running(self) -> str:
        with self._lock:
            self._last_activity = time.time()
            if self._server is not None:
                return f"http://127.0.0.1:{self._port}/"

            parent = self

            class Handler(BaseHTTPRequestHandler):
                protocol_version = "HTTP/1.1"

                def log_message(self, format: str, *args: Any) -> None:
                    return

                def _touch(self) -> None:
                    parent._last_activity = time.time()

                def _send_json(self, data: Any, status: int = 200) -> None:
                    body = json.dumps(data, separators=(",", ":")).encode("utf-8")
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(body)

                def _read_json(self) -> dict[str, Any]:
                    length = int(self.headers.get("Content-Length", "0") or "0")
                    if length <= 0 or length > 8_000_000:
                        return {}
                    raw = self.rfile.read(length)
                    try:
                        obj = json.loads(raw.decode("utf-8"))
                        return obj if isinstance(obj, dict) else {}
                    except Exception:
                        return {}

                def do_GET(self) -> None:
                    self._touch()
                    parsed_url = urlparse(self.path)
                    path = parsed_url.path

                    if path == "/" or path == "/index.html":
                        html = INDEX_HTML_PATH.read_bytes()
                        self.send_response(HTTPStatus.OK)
                        self.send_header("Content-Type", "text/html; charset=utf-8")
                        self.send_header("Content-Length", str(len(html)))
                        self.send_header("Cache-Control", "no-store")
                        self.end_headers()
                        self.wfile.write(html)
                        return

                    if path == "/api/sound_file":
                        qs = parse_qs(parsed_url.query)
                        sid = (qs.get("id") or [""])[0]
                        resolved = resolve_sound_file(sid)
                        if not resolved:
                            self.send_response(404)
                            self.end_headers()
                            return
                        file_path, mime = resolved
                        data = file_path.read_bytes()
                        self.send_response(HTTPStatus.OK)
                        self.send_header("Content-Type", mime)
                        self.send_header("Content-Length", str(len(data)))
                        self.send_header("Cache-Control", "public, max-age=3600")
                        self.end_headers()
                        self.wfile.write(data)
                        return

                    if path == "/api/state":
                        settings = parent.storage.get_settings()
                        follows = [
                            f for f in parent.storage.list_follows()
                            if f["provider"] in ("sofascore", "fotmob", "cricbuzz")
                        ]
                        self._send_json(
                            {
                                "settings": settings,
                                "auto_start": is_auto_start_enabled(),
                                "toggle_meta": NOTIFY_TOGGLE_META,
                                "sound_catalog": list_all_sounds(),
                                "custom_sounds": list_custom_sounds(),
                                "follows": follows,
                                "schedule": parent.scheduler.get_status_snapshot(),
                            }
                        )
                        return

                    if path == "/api/export":
                        data = {
                            "version": 1,
                            "settings": parent.storage.get_settings(),
                            "follows": [
                                f for f in parent.storage.list_follows()
                                if f["provider"] in ("sofascore", "fotmob", "cricbuzz")
                            ],
                        }
                        self._send_json(data)
                        return

                    self._send_json({"error": "Not found"}, status=404)

                def do_POST(self) -> None:
                    self._touch()
                    path = urlparse(self.path).path
                    body = self._read_json()

                    if path == "/api/heartbeat":
                        self._send_json({"ok": True})
                        return

                    if path == "/api/close":
                        self._send_json({"ok": True})
                        threading.Thread(target=parent.stop, daemon=True).start()
                        return

                    if path == "/api/refresh":
                        parent.scheduler.trigger_refresh(resync_schedule=True)
                        self._send_json({"ok": True})
                        return

                    if path == "/api/search":
                        q = str(body.get("query") or "").strip()
                        sport = str(body.get("sport") or "all")
                        results: list[SearchResult] = []
                        if sport in ("all", "football"):
                            results.extend(parent.fotmob.search(q, sport))
                        if sport in ("all", "cricket"):
                            results.extend(parent.cricbuzz.search(q, sport))
                        if sport == "motorsport" or (not results and not parent.sofascore.is_blocked()):
                            results.extend(parent.sofascore.search(q, sport))
                        items = [asdict(r) for r in results]
                        self._send_json({"results": items})
                        return

                    if path == "/api/import_url":
                        raw_url = str(body.get("url") or "").strip()
                        res = (
                            parent.fotmob.parse_url(raw_url)
                            or parent.cricbuzz.parse_url(raw_url)
                            or parse_sofascore_url(raw_url, parent.sofascore)
                        )
                        if not res:
                            self._send_json(
                                {"ok": False, "error": "Paste a valid FotMob, Cricbuzz, or Sofascore URL."},
                                status=400,
                            )
                            return
                        sp_pin = "sofascore" if (res.provider == "sofascore" and (res.sport == "motorsport" or not parent.fotmob._resolve_id(res.entity_type, res.entity_id, res.name, provider="sofascore", subtitle=res.subtitle))) else "auto"
                        row = parent.storage.add_follow(
                            provider=res.provider,
                            entity_type=res.entity_type,
                            entity_id=res.entity_id,
                            name=res.name,
                            sport=res.sport,
                            slug=res.slug,
                            subtitle=res.subtitle,
                            source_provider=sp_pin,
                        )
                        parent.scheduler.trigger_refresh(resync_schedule=True)
                        self._send_json({"ok": True, "follow": row})
                        return

                    if path == "/api/import_profile":
                        items = body.get("follows") or []
                        count = 0
                        if isinstance(items, list):
                            for it in items:
                                if not isinstance(it, dict):
                                    continue
                                if it.get("provider", "sofascore") == "sofascore" and it.get("entity_id"):
                                    parent.storage.add_follow(
                                        provider="sofascore",
                                        entity_type=str(it.get("entity_type") or "team"),
                                        entity_id=str(it["entity_id"]),
                                        name=str(it.get("name") or it["entity_id"]),
                                        sport=str(it.get("sport") or "football"),
                                        slug=str(it.get("slug") or ""),
                                        subtitle=str(it.get("subtitle") or ""),
                                        overrides=it.get("overrides") if isinstance(it.get("overrides"), dict) else None,
                                    )
                                    count += 1
                        parent.scheduler.trigger_refresh(resync_schedule=True)
                        self._send_json({"ok": True, "imported": count})
                        return

                    if path == "/api/follows":
                        prov = str(body.get("provider") or "fotmob")
                        etype = str(body.get("entity_type") or "team")
                        eid = str(body.get("entity_id") or "")
                        name = str(body.get("name") or "")
                        sport = str(body.get("sport") or "football")
                        sub = str(body.get("subtitle") or "")
                        sp_pin = body.get("source_provider")
                        if not sp_pin:
                            if sport == "motorsport":
                                sp_pin = "sofascore"
                            elif prov == "sofascore" and sport == "football" and not parent.fotmob._resolve_id(etype, eid, name, provider="sofascore", subtitle=sub):
                                sp_pin = "sofascore"
                            else:
                                sp_pin = "auto"
                        row = parent.storage.add_follow(
                            provider=prov,
                            entity_type=etype,
                            entity_id=eid,
                            name=name,
                            sport=sport,
                            slug=str(body.get("slug") or ""),
                            subtitle=sub,
                            overrides=body.get("overrides") if isinstance(body.get("overrides"), dict) else None,
                            source_provider=str(sp_pin),
                        )
                        parent.scheduler.trigger_refresh(resync_schedule=True)
                        self._send_json({"ok": True, "follow": row})
                        return

                    if path == "/api/follows/update":
                        fid = int(body.get("id") or 0)
                        enabled = body.get("enabled")
                        overrides = body.get("overrides")
                        sp_pin = body.get("source_provider")
                        updated = parent.storage.update_follow(
                            fid,
                            enabled=None if enabled is None else bool(enabled),
                            overrides=overrides if isinstance(overrides, dict) else None,
                            source_provider=None if sp_pin is None else str(sp_pin),
                        )
                        parent.scheduler.trigger_refresh(resync_schedule=(sp_pin is not None))
                        self._send_json({"ok": updated is not None, "follow": updated})
                        return

                    if path == "/api/follows/delete":
                        fid = int(body.get("id") or 0)
                        ok = parent.storage.remove_follow(fid)
                        parent.scheduler.trigger_refresh(resync_schedule=True)
                        self._send_json({"ok": ok})
                        return

                    if path == "/api/settings":
                        if "auto_start" in body:
                            set_auto_start(bool(body["auto_start"]))
                        patch = {k: v for k, v in body.items() if k != "auto_start"}
                        resync = ("provider_mode" in patch) or ("provider_priority" in patch)
                        saved = parent.storage.update_settings(patch)
                        parent.scheduler.trigger_refresh(resync_schedule=resync, reset_backoff=resync)
                        if parent.on_tray_update:
                            parent.on_tray_update()
                        self._send_json({"ok": True, "settings": saved, "auto_start": is_auto_start_enabled()})
                        return

                    if path == "/api/custom_sounds/upload":
                        fname = str(body.get("filename") or "").strip()
                        label = str(body.get("label") or "").strip()
                        b64 = str(body.get("data_b64") or "")
                        assign_to = str(body.get("assign_to") or "").strip()
                        if "," in b64 and b64.startswith("data:"):
                            b64 = b64.split(",", 1)[1]
                        try:
                            raw_bytes = base64.b64decode(b64)
                            entry = save_custom_sound(fname, raw_bytes, custom_label=label)
                            if assign_to and assign_to in DEFAULT_EVENT_SOUNDS:
                                parent.storage.update_settings({"event_sounds": {assign_to: entry["id"]}})
                            self._send_json({"ok": True, "sound": entry})
                        except Exception as exc:
                            self._send_json({"ok": False, "error": str(exc)}, status=400)
                        return

                    if path == "/api/custom_sounds/delete":
                        sid = str(body.get("sound_id") or "")
                        ok = delete_custom_sound(sid)
                        if ok:
                            cur_sounds = parent.storage.get_settings().get("event_sounds") or {}
                            revert = {
                                k: DEFAULT_EVENT_SOUNDS[k]
                                for k, v in cur_sounds.items()
                                if v == sid and k in DEFAULT_EVENT_SOUNDS
                            }
                            if revert:
                                parent.storage.update_settings({"event_sounds": revert})
                        self._send_json({"ok": ok})
                        return

                    if path == "/api/preview_sound":
                        sid = str(body.get("sound_id") or "win_default")
                        settings = parent.storage.get_settings()
                        vol = int(body.get("volume") or settings.get("sound_volume", 40))
                        if sid == "win_default":
                            parent.notifier.send(
                                title="Sound Preview",
                                body="Windows Default Notification Sound",
                                attribution="Sofascore Notifier",
                                sound=True,
                                sound_id="win_default",
                                volume=vol,
                            )
                        elif sid != "silent":
                            play_sound_async(sid, volume=vol)
                        self._send_json({"ok": True})
                        return

                    if path == "/api/test_toast":
                        kind = str(body.get("kind") or "football")
                        settings = parent.storage.get_settings()
                        sound = bool(settings.get("sound_enabled", True))
                        vol = int(settings.get("sound_volume", 40))
                        esounds = settings.get("event_sounds") or {}
                        if kind == "cricket":
                            ok, err = parent.notifier.send_blocking(
                                title="WICKET! India 142/4 (16.3 ov)",
                                body="Suryakumar Yadav 48(29) — c Salt b Archer\nTest Notification (Click to open Sofascore)",
                                attribution="T20 World Cup • Sofascore Cricket",
                                launch_url="https://www.sofascore.com/cricket",
                                sound=sound,
                                sound_id=esounds.get("cr_wickets", "wicket_strike"),
                                volume=vol,
                            )
                        elif kind == "red_card":
                            ok, err = parent.notifier.send_blocking(
                                title="RED CARD! Casemiro (75')",
                                body="Manchester United (2nd Yellow -> Red Card)\nManchester United 1 - 1 Arsenal",
                                attribution="Premier League • Sofascore",
                                launch_url="https://www.sofascore.com/football",
                                sound=sound,
                                sound_id=esounds.get("fb_red_cards", "red_card_buzzer"),
                                volume=vol,
                            )
                        elif kind == "var":
                            ok, err = parent.notifier.send_blocking(
                                title="VAR Update (80'): Goal Disallowed / Overturned",
                                body="Rasmus Hojlund — Offside\nManchester United 1 - 1 Arsenal",
                                attribution="Premier League • Sofascore",
                                launch_url="https://www.sofascore.com/football",
                                sound=sound,
                                sound_id=esounds.get("fb_var_disallowed", "var_disallowed"),
                                volume=vol,
                            )
                        else:
                            ok, err = parent.notifier.send_blocking(
                                title="62' GOAL !! Manchester United",
                                body="⚽ Bruno Fernandes (Assist: Amad Diallo)\nManchester United [2]-1 Arsenal",
                                attribution="Premier League • Sofascore",
                                launch_url="https://www.sofascore.com/football",
                                sound=sound,
                                sound_id=esounds.get("fb_goals", "goal_anthem"),
                                volume=vol,
                            )
                        self._send_json({"ok": ok, "error": err})
                        return

                    self._send_json({"error": "Not found"}, status=404)

            self._server = _FastHTTPServer(("127.0.0.1", 0), Handler)
            self._port = self._server.server_address[1]
            self._thread = threading.Thread(
                target=self._server.serve_forever, name="WebUIServer", daemon=True
            )
            self._thread.start()

            self._watchdog_thread = threading.Thread(
                target=self._idle_watchdog, name="WebUIWatchdog", daemon=True
            )
            self._watchdog_thread.start()
            log.info("On-demand Web UI started at http://127.0.0.1:%d/", self._port)
            return f"http://127.0.0.1:{self._port}/"

    def _idle_watchdog(self) -> None:
        while True:
            time.sleep(15)
            with self._lock:
                if self._server is None:
                    return
                if time.time() - self._last_activity > IDLE_TIMEOUT_SEC:
                    log.info("Web UI idle timeout reached; shutting down server to free memory.")
                    break
        self.stop()

    def stop(self) -> None:
        with self._lock:
            srv = self._server
            self._server = None
            self._port = 0
        if srv is not None:
            try:
                srv.shutdown()
                srv.server_close()
            except Exception:
                pass
            log.info("On-demand Web UI stopped.")
