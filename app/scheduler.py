"""Smart 3-source failover scheduler (Sofascore -> ESPN -> FotMob) with strict deduplication."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import ctypes
from ctypes import wintypes
from datetime import datetime
import gc
import logging
import random
import threading
import time
from typing import Any, Callable

from app.events import cross_provider_match_sig, diff_match_events
from app.logos import LogoManager
from app.notifier import WindowsToastNotifier
from app.providers.base import MatchEvent, MatchSummary
from app.providers.cricbuzz import CricbuzzProvider
from app.providers.espn import ESPNFallbackProvider, follow_effective_name, norm_team_key
from app.providers.fotmob import FOTMOB_TO_SOFASCORE_LEAGUES, FotMobProvider, KNOWN_SOFASCORE_TO_FOTMOB_LEAGUES
from app.providers.sofascore import SofascoreProvider
from app.storage import Storage

log = logging.getLogger(__name__)

_k32 = ctypes.windll.kernel32
_k32.GetCurrentProcess.restype = wintypes.HANDLE
_k32.SetProcessWorkingSetSize.argtypes = [wintypes.HANDLE, ctypes.c_size_t, ctypes.c_size_t]
_k32.SetProcessWorkingSetSize.restype = wintypes.BOOL

DEFAULT_CHAIN = ["fotmob", "espn", "sofascore"]


def _trim_working_set() -> None:
    """Ask Windows to trim unused startup/sync memory pages while sleeping."""
    try:
        max_size = ctypes.c_size_t(-1).value
        _k32.SetProcessWorkingSetSize(_k32.GetCurrentProcess(), max_size, max_size)
    except Exception:
        pass


def resolve_toggle_for_follows(
    toggle_key: str,
    global_prefs: dict[str, bool],
    matched_follows: list[dict[str, Any]],
) -> bool:
    """Resolve whether an event toggle is enabled, respecting per-follow overrides.

    Specificity order: match > team > league > global default.
    """
    global_default = bool(global_prefs.get(toggle_key, True))
    if not matched_follows:
        return global_default

    for etype in ("match", "team", "league"):
        explicit_vals = [
            bool(f["overrides"][toggle_key])
            for f in matched_follows
            if f.get("entity_type") == etype and toggle_key in (f.get("overrides") or {})
        ]
        if explicit_vals:
            return any(explicit_vals)
    return global_default


class SmartScheduler:
    """Adaptive background scheduler with 3-source failover (Sofascore -> ESPN -> FotMob)."""

    def __init__(
        self,
        storage: Storage,
        notifier: WindowsToastNotifier,
        sofascore: SofascoreProvider,
        on_status_change: Callable[[str], None] | None = None,
        logo_manager: LogoManager | None = None,
        espn: ESPNFallbackProvider | None = None,
        fotmob: FotMobProvider | None = None,
        cricbuzz: CricbuzzProvider | None = None,
    ) -> None:
        self.storage = storage
        self.notifier = notifier
        self.sofascore = sofascore
        self.espn = espn or ESPNFallbackProvider()
        self.fotmob = fotmob or FotMobProvider(storage=storage)
        self.cricbuzz = cricbuzz or CricbuzzProvider(storage=storage)
        self.on_status_change = on_status_change
        self.logo_manager = logo_manager

        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._force_schedule_sync = threading.Event()
        self._thread: threading.Thread | None = None

        self._state_lock = threading.RLock()
        self._tracked: dict[str, MatchSummary] = {}  # cross_provider_match_sig -> MatchSummary
        self._last_detail_poll: dict[str, float] = {}
        self._live_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="LivePoll")
        self._last_schedule_sync: float = 0.0
        self._last_sync_date: str = ""
        self._active_mode: str = "fotmob"  # "fotmob" | "espn" | "sofascore" | "failover"
        self._active_label: str = "FotMob"
        self._status_text: str = "Initializing..."

        self._load_cached_schedule()

    @staticmethod
    def _get_provider_chain(settings: dict[str, Any]) -> list[str]:
        mode = str(settings.get("provider_mode") or "auto").lower()
        if mode in ("sofascore", "fotmob", "espn"):
            return [mode]
        raw = settings.get("provider_priority")
        if isinstance(raw, list) and raw:
            valid = [str(p).lower() for p in raw if str(p).lower() in ("sofascore", "fotmob", "espn")]
            if valid:
                return valid
        return list(DEFAULT_CHAIN)

    @classmethod
    def _prio_map(cls, settings: dict[str, Any]) -> dict[str, int]:
        chain = cls._get_provider_chain(settings)
        out = {p: idx for idx, p in enumerate(chain)}
        for p in DEFAULT_CHAIN:
            out.setdefault(p, 9)
        return out

    def _load_cached_schedule(self) -> None:
        raw_list = self.storage.get_kv("cached_schedule", [])
        if not isinstance(raw_list, list):
            return
        now = time.time()
        restored: dict[str, MatchSummary] = {}
        for item in raw_list:
            if not isinstance(item, dict) or not item.get("match_id"):
                continue
            ts = int(item.get("start_ts") or 0)
            stype_cached = str(item.get("status_type") or "notstarted")
            if stype_cached not in ("inprogress", "interrupted", "stumps") and ts and ts < now - 12 * 3600:
                continue
            m = MatchSummary(
                provider=str(item.get("provider") or "sofascore"),
                match_id=str(item["match_id"]),
                sport=str(item.get("sport") or "football"),
                league_id=str(item.get("league_id") or ""),
                league_name=str(item.get("league_name") or ""),
                home_id=str(item.get("home_id") or ""),
                home_name=str(item.get("home_name") or ""),
                away_id=str(item.get("away_id") or ""),
                away_name=str(item.get("away_name") or ""),
                start_ts=ts,
                status_type=str(item.get("status_type") or "notstarted"),
                status_desc=str(item.get("status_desc") or ""),
                home_score=str(item.get("home_score") or ""),
                away_score=str(item.get("away_score") or ""),
                minute_display=str(item.get("minute_display") or ""),
                url=str(item.get("url") or ""),
                slug=str(item.get("slug") or ""),
            )
            restored[cross_provider_match_sig(m)] = m
        if restored:
            with self._state_lock:
                self._tracked = restored

    def _save_cached_schedule(self) -> None:
        with self._state_lock:
            items = [
                {
                    "provider": m.provider,
                    "match_id": m.match_id,
                    "sport": m.sport,
                    "league_id": m.league_id,
                    "league_name": m.league_name,
                    "home_id": m.home_id,
                    "home_name": m.home_name,
                    "away_id": m.away_id,
                    "away_name": m.away_name,
                    "start_ts": m.start_ts,
                    "status_type": m.status_type,
                    "status_desc": m.status_desc,
                    "home_score": m.home_score,
                    "away_score": m.away_score,
                    "minute_display": m.minute_display,
                    "url": m.url,
                    "slug": m.slug,
                }
                for m in list(self._tracked.values())[:400]
            ]
        self.storage.set_kv("cached_schedule", items)

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._force_schedule_sync.set()
        self._thread = threading.Thread(target=self._run_loop, name="SmartScheduler", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        if self._thread:
            self._thread.join(timeout=3)

    def trigger_refresh(self, resync_schedule: bool = True, reset_backoff: bool = False) -> None:
        if reset_backoff:
            self.sofascore._backoff_until = 0.0
            self.fotmob._backoff_until = 0.0
        if resync_schedule:
            self._force_schedule_sync.set()
        self._wake_event.set()

    def get_status_snapshot(self) -> dict[str, Any]:
        with self._state_lock:
            matches = list(self._tracked.values())
            status_text = self._status_text
            last_sync = int(self._last_schedule_sync)

        now = time.time()
        today_date = datetime.fromtimestamp(now).date()
        live = [m for m in matches if m.status_type in ("inprogress", "interrupted")]
        ended: list[MatchSummary] = []
        for m in matches:
            if m.status_type == "stumps":
                ended.append(m)
            elif m.status_type == "finished":
                raw = m.raw or {}
                end_ts = int(raw.get("end_ts") or 0) if isinstance(raw, dict) else 0
                if end_ts and datetime.fromtimestamp(end_ts).date() == today_date:
                    ended.append(m)
                elif m.start_ts == 0 or datetime.fromtimestamp(m.start_ts).date() == today_date or (0 <= now - m.start_ts <= 14 * 3600):
                    ended.append(m)
        ended.sort(key=lambda x: (0 if x.status_type == "stumps" else 1, -(x.start_ts or 0)))

        upcoming = sorted(
            [m for m in matches if m.status_type == "notstarted" and m.start_ts > 0],
            key=lambda x: x.start_ts,
        )

        def _ser(m: MatchSummary) -> dict[str, Any]:
            return {
                "provider": m.provider,
                "match_id": m.match_id,
                "sport": m.sport,
                "league_name": m.league_name,
                "home_id": m.home_id,
                "away_id": m.away_id,
                "home_name": m.home_name,
                "away_name": m.away_name,
                "home_score": m.home_score,
                "away_score": m.away_score,
                "status_type": m.status_type,
                "status_desc": m.status_desc,
                "minute_display": m.minute_display,
                "start_ts": m.start_ts,
                "url": m.url,
            }

        return {
            "status_text": status_text,
            "last_sync_ts": last_sync,
            "live_matches": [_ser(m) for m in live],
            "ended_matches": [_ser(m) for m in ended],
            "upcoming_matches": [_ser(m) for m in upcoming],
        }

    def _set_status(self, text: str) -> None:
        with self._state_lock:
            changed = text != self._status_text
            self._status_text = text
        if changed and self.on_status_change:
            self.on_status_change(text)

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            self._wake_event.clear()
            try:
                sleep_sec = self._tick()
            except Exception:
                log.exception("Scheduler tick error")
                sleep_sec = 30.0

            if sleep_sec >= 120.0:
                _trim_working_set()
            self._wake_event.wait(timeout=max(1.0, sleep_sec))

    def _tick(self) -> float:
        settings = self.storage.get_settings()
        follows = [
            f for f in self.storage.list_follows(enabled_only=True)
            if f["provider"] in ("sofascore", "fotmob", "cricbuzz")
        ]

        if not follows:
            with self._state_lock:
                self._tracked.clear()
            self._set_status("No active follows (click Manage to add)")
            return 3600.0

        now = time.time()
        chain = self._get_provider_chain(settings)
        prio_map = self._prio_map(settings)
        top_provider = chain[0]
        top_recovered = (
            self._active_mode != top_provider
            and (
                (top_provider == "sofascore" and not self.sofascore.is_blocked())
                or (top_provider == "fotmob" and not self.fotmob.is_blocked())
                or (top_provider == "espn")
            )
        )
        today_str = datetime.now().strftime("%Y-%m-%d")
        need_sync = (
            self._force_schedule_sync.is_set()
            or self._last_sync_date != today_str
            or (now - self._last_schedule_sync) > 6 * 3600
            or top_recovered
        )

        if need_sync:
            self._force_schedule_sync.clear()
            self._sync_schedule(follows, settings=settings)
            self._last_schedule_sync = time.time()
            self._last_sync_date = today_str
            self.storage.prune_old_records()

        now = time.time()
        with self._state_lock:
            tracked_list = list(self._tracked.values())

        live_targets: list[MatchSummary] = []
        prematch_targets: list[MatchSummary] = []

        for m in tracked_list:
            if m.status_type in ("inprogress", "interrupted"):
                live_targets.append(m)
            elif m.status_type == "notstarted" and m.start_ts > 0:
                delta = m.start_ts - now
                if -4 * 3600 <= delta <= 5 * 60:
                    live_targets.append(m)
                elif delta <= 65 * 60:
                    prematch_targets.append(m)

        changed_sigs: set[str] = set()
        if "sofascore" in chain and self._active_mode == "sofascore" and not self.sofascore.is_blocked():
            ss_sports = {f["sport"] for f in follows}
            if ss_sports and (live_targets or prematch_targets):
                any_changed, live_feed = self.sofascore.fetch_live_matches_fast(ss_sports, use_etag=True)
                if self.sofascore.is_blocked():
                    if len(chain) > 1:
                        self._sync_schedule(follows, settings=settings)
                elif any_changed:
                    changed_sigs = self._merge_live_feed(live_feed, follows, prio_map=prio_map)
                    live_feed_ids = {m.match_id for m in live_feed}
                    for m in live_targets:
                        if m.provider == "sofascore" and m.status_type == "inprogress" and m.match_id not in live_feed_ids:
                            changed_sigs.add(cross_provider_match_sig(m))
        elif "espn" in chain and any(m.provider == "espn" for m in live_targets + prematch_targets):
            espn_feed = self.espn.fetch_matches_for_follows(follows)
            if espn_feed:
                changed_sigs = self._merge_live_feed(espn_feed, follows, prio_map=prio_map)
                if self.logo_manager and self.espn.last_logo_urls:
                    self.logo_manager.prefetch_logo_urls(self.espn.last_logo_urls)

        with self._state_lock:
            tracked_list = list(self._tracked.values())
        live_targets = [
            m for m in tracked_list
            if m.status_type in ("inprogress", "interrupted")
            or (m.status_type == "notstarted" and m.start_ts > 0 and -4 * 3600 <= (m.start_ts - now) <= 5 * 60)
        ]
        prematch_targets = [
            m for m in tracked_list
            if (m.status_type == "notstarted" and m.start_ts > 0 and 5 * 60 < (m.start_ts - now) <= 65 * 60)
            or m.status_type == "stumps"
        ]

        poll_targets: list[tuple[MatchSummary, dict[str, Any] | None]] = []
        live_sigs = {cross_provider_match_sig(m) for m in live_targets}
        poll_interval = float(settings.get("poll_interval_sec", 5))
        for m in live_targets + prematch_targets:
            if m.provider == "sofascore" and self.sofascore.is_blocked():
                continue
            sig = cross_provider_match_sig(m)
            prev_state = self.storage.get_snapshot(m.provider, m.match_id)
            last_det = self._last_detail_poll.get(sig, 0.0)
            has_pending = bool(prev_state and prev_state.get("pending_goals"))
            if m.provider == "sofascore":
                det_interval = 28.0
            elif sig in live_sigs:
                det_interval = 0.0  # poll every live tick without skipping
            elif m.status_type == "stumps":
                det_interval = 180.0  # check gently every 3m so next day resumes automatically
            else:
                det_interval = max(20.0, poll_interval)
            need_details = (
                (sig in changed_sigs)
                or (prev_state is None)
                or has_pending
                or ((now - last_det) >= det_interval)
            )
            if need_details:
                poll_targets.append((m, prev_state))

        if len(poll_targets) > 1 and self._active_mode != "sofascore":
            futs = {
                self._live_pool.submit(self._poll_single_match, m, follows, settings, prev_state): cross_provider_match_sig(m)
                for m, prev_state in poll_targets
            }
            for fut in as_completed(futs):
                sig = futs[fut]
                try:
                    fut.result()
                except Exception as exc:
                    log.debug("Parallel live poll error: %s", exc)
                self._last_detail_poll[sig] = time.time()
        else:
            for m, prev_state in poll_targets:
                if self._stop_event.is_set():
                    break
                self._poll_single_match(m, follows, settings, prev_state=prev_state)
                self._last_detail_poll[cross_provider_match_sig(m)] = time.time()

        self._check_pre_kickoff_reminders(tracked_list, follows, settings, now)
        self._check_morning_digest(tracked_list, settings)

        return self._compute_next_sleep(settings)

    def _dedupe_into_map(
        self,
        items: list[MatchSummary],
        base_map: dict[str, MatchSummary] | None = None,
        prio_map: dict[str, int] | None = None,
    ) -> dict[str, MatchSummary]:
        """Deduplicate matches across Sofascore, FotMob, and ESPN by normalized match signature."""
        now = time.time()
        pmap = prio_map or {p: idx for idx, p in enumerate(DEFAULT_CHAIN)}
        out: dict[str, MatchSummary] = dict(base_map or {})
        for m in items:
            if m.status_type not in ("inprogress", "interrupted", "stumps") and (
                m.start_ts > 0 and not (now - 12 * 3600 <= m.start_ts <= now + 7 * 86400)
            ):
                continue
            sig = cross_provider_match_sig(m)
            existing = out.get(sig)
            if existing is None:
                out[sig] = m
                continue
            p_new = pmap.get(m.provider, 9)
            p_old = pmap.get(existing.provider, 9)
            if p_new < p_old:
                out[sig] = m
            elif p_new == p_old and m.status_type == "inprogress" and existing.status_type != "inprogress":
                out[sig] = m
        return out

    def _sync_backup_chain(
        self,
        backup_order: list[str],
        follows: list[dict[str, Any]],
        prio_map: dict[str, int],
        locked_mode: bool = False,
    ) -> None:
        """Pull football fixtures along the ordered backup chain without duplicates."""
        merged: dict[str, MatchSummary] = {}
        used_providers: list[str] = []
        logo_urls: dict[str, str] = {}
        fb_pool = [
            f for f in follows
            if f.get("sport") == "football" and f.get("source_provider", "auto") != "sofascore"
        ]

        for prov in backup_order:
            covered_follow_ids: set[int] = set()
            for m in merged.values():
                for f in self._match_follows(m, fb_pool):
                    covered_follow_ids.add(int(f["id"]))
            remaining = [
                f for f in fb_pool
                if int(f["id"]) not in covered_follow_ids
            ]
            if not fb_pool or (merged and not remaining):
                break
            targets = remaining if merged else fb_pool

            fetched: list[MatchSummary] = []
            if prov == "fotmob" and not self.fotmob.is_blocked():
                fetched = self.fotmob.fetch_matches_for_follows(targets, max_entities=25)
                if fetched:
                    logo_urls.update(self.fotmob.last_logo_urls)
            elif prov == "espn":
                fetched = self.espn.fetch_matches_for_follows(targets)
                if fetched:
                    logo_urls.update(self.espn.last_logo_urls)

            if fetched:
                before = len(merged)
                merged = self._dedupe_into_map(fetched, base_map=merged, prio_map=prio_map)
                if len(merged) > before or not used_providers:
                    label = "FotMob" if prov == "fotmob" else "ESPN"
                    used_providers.append(label)

        # Fetch Cricket matches independently via Cricbuzz without interfering with Football
        cr_follows = [f for f in follows if f.get("sport") == "cricket"]
        if cr_follows and not self.cricbuzz.is_blocked():
            cb_items = self.cricbuzz.fetch_matches_for_follows(cr_follows)
            if cb_items:
                merged = self._dedupe_into_map(cb_items, base_map=merged, prio_map=prio_map)
                logo_urls.update(self.cricbuzz.last_logo_urls)
                if "Cricbuzz" not in used_providers:
                    used_providers.append("Cricbuzz")

        # Targeted polite Sofascore sync strictly for follows pinned to Sofascore or Motorsport/F1
        ss_follows = [
            f for f in follows
            if f.get("sport") != "cricket"
            and (f.get("source_provider") == "sofascore" or f.get("sport") == "motorsport")
        ]
        if ss_follows and not locked_mode and not self.sofascore.is_blocked():
            ss_items: list[MatchSummary] = []
            for idx_ss, f in enumerate(ss_follows):
                if self.sofascore.is_blocked():
                    break
                if idx_ss > 0:
                    time.sleep(0.55)
                etype = f["entity_type"]
                eid = str(f["entity_id"])
                sport = str(f.get("sport") or "football")
                if etype == "team":
                    res = self.sofascore.fetch_team_upcoming(eid, sport, include_last=False)
                elif etype == "league":
                    res = self.sofascore.fetch_league_upcoming(eid, sport, include_last=False)
                elif etype == "match":
                    one = self.sofascore.fetch_single_match(eid, sport)
                    res = [one] if one else []
                else:
                    res = []
                for m in res:
                    if self._match_follows(m, [f]):
                        ss_items.append(m)
            if ss_items:
                merged = self._dedupe_into_map(ss_items, base_map=merged, prio_map=prio_map)
                if "Sofascore" not in used_providers:
                    used_providers.append("Sofascore")

        if not merged:
            log.warning("Backup providers (%s) returned 0 matches; preserving cached schedule.", ",".join(backup_order))
            return

        # Immediately refresh any live/imminent FotMob matches via _next/data BEFORE exposing _tracked
        # so stale CDN overview snapshots (e.g. 64') never appear in the Tray Menu or Web UI.
        now_ts = time.time()
        live_fm = [
            (sig, m) for sig, m in merged.items()
            if m.provider == "fotmob" and (
                m.status_type in ("inprogress", "interrupted")
                or (m.status_type == "notstarted" and m.start_ts > 0 and -4 * 3600 <= (m.start_ts - now_ts) <= 5 * 60)
            )
        ]
        if live_fm:
            def _hydrate_live(pair: tuple[str, MatchSummary]) -> tuple[str, MatchSummary]:
                sig_k, ms_k = pair
                det = self.fotmob.fetch_match_details(ms_k)
                if isinstance(det, dict) and det.get("header"):
                    prev_s = self.storage.get_snapshot(ms_k.provider, ms_k.match_id)
                    evs_k, nxt_k = diff_match_events(ms_k, det, prev_s)
                    self.storage.save_snapshot(ms_k.provider, ms_k.match_id, ms_k.sport, nxt_k)
                    ms_k.status_type = str(nxt_k.get("status_type") or ms_k.status_type)
                    ms_k.status_desc = str(nxt_k.get("status_desc") or ms_k.status_desc)
                    ms_k.minute_display = ms_k.status_desc
                    ms_k.home_score = str(nxt_k.get("home_score") if nxt_k.get("home_score") is not None else ms_k.home_score)
                    ms_k.away_score = str(nxt_k.get("away_score") if nxt_k.get("away_score") is not None else ms_k.away_score)
                    self._last_detail_poll[sig_k] = time.time()
                    if evs_k:
                        matched_k = self._match_follows(ms_k, follows)
                        cfg_k = self.storage.get_settings()
                        for ev_item in evs_k:
                            self._dispatch_event(ev_item, matched_k, cfg_k)
                return sig_k, ms_k

            for sig_k, hydrated_m in self._live_pool.map(_hydrate_live, live_fm):
                merged[sig_k] = hydrated_m

        with self._state_lock:
            for sig, old_m in self._tracked.items():
                if sig in merged:
                    cand = merged[sig]
                    if old_m.status_type == "finished" and cand.status_type != "finished":
                        merged[sig] = old_m
                    elif (
                        old_m.provider == cand.provider == "fotmob"
                        and old_m.status_type == "inprogress"
                        and cand.status_type == "inprogress"
                        and (old_m.home_score.isdigit() and cand.home_score.isdigit())
                        and (
                            int(old_m.home_score) + int(old_m.away_score)
                            > int(cand.home_score) + int(cand.away_score)
                        )
                    ):
                        # Preserve fresher live _next/data scoreline over stale league overview SSR cache
                        merged[sig] = old_m
            self._tracked = merged

        if self.logo_manager:
            live_first = [m for m in merged.values() if m.status_type in ("inprogress", "interrupted")]
            up_first = sorted(
                [m for m in merged.values() if m.status_type == "notstarted" and m.start_ts > 0],
                key=lambda x: x.start_ts,
            )[:12]
            prio_tids = [tid for m in (live_first + up_first) for tid in (m.home_id, m.away_id) if tid]
            if prio_tids:
                self.logo_manager.prefetch_teams(prio_tids, block=True)
            if logo_urls:
                self.logo_manager.prefetch_logo_urls(logo_urls, priority_ids=prio_tids)

        self._active_label = "+".join(used_providers) if used_providers else "Failover"
        if not locked_mode and backup_order and used_providers:
            pass
        self._save_cached_schedule()
        log.info("Synced via %s: %d unique matches active.", self._active_label, len(merged))

    def _sync_sofascore_only(self, follows: list[dict[str, Any]], prio_map: dict[str, int]) -> bool:
        """Fetch Sofascore schedule; return True if Sofascore succeeded without blocking."""
        all_items: list[MatchSummary] = []
        if self.sofascore.is_blocked():
            return False

        main_tid = threading.get_ident()

        def _fetch_one(f: dict[str, Any]) -> list[MatchSummary]:
            try:
                if self.sofascore.is_blocked():
                    return []
                time.sleep(0.18)
                etype = f["entity_type"]
                eid = f["entity_id"]
                sport = f["sport"]
                if etype == "team":
                    return self.sofascore.fetch_team_upcoming(eid, sport, include_last=False)
                if etype == "league":
                    return self.sofascore.fetch_league_upcoming(eid, sport, include_last=False)
                if etype == "match":
                    one = self.sofascore.fetch_single_match(eid, sport)
                    return [one] if one else []
                return []
            finally:
                if threading.get_ident() != main_tid:
                    self.sofascore.close_current_thread_session()

        def _fetch_live_worker(sports_set: set[str]) -> list[MatchSummary]:
            try:
                if self.sofascore.is_blocked():
                    return []
                return self.sofascore.fetch_live_matches(sports_set)
            finally:
                if threading.get_ident() != main_tid:
                    self.sofascore.close_current_thread_session()

        ss_sports = {f["sport"] for f in follows}
        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                futs = [pool.submit(_fetch_one, f) for f in follows]
                if ss_sports:
                    futs.append(pool.submit(_fetch_live_worker, ss_sports))
                for fut in as_completed(futs):
                    try:
                        for m in fut.result():
                            if isinstance(m, MatchSummary) and self._match_follows(m, follows):
                                all_items.append(m)
                    except Exception as exc:
                        log.debug("Parallel follow sync item error: %s", exc)
        finally:
            self.sofascore.close_extra_sessions()
            gc.collect()

        if self.sofascore.is_blocked() or not all_items:
            return False

        self._active_mode = "sofascore"
        self._active_label = "Sofascore"
        new_map = self._dedupe_into_map(all_items, prio_map=prio_map)
        with self._state_lock:
            for sig, old_m in self._tracked.items():
                if sig in new_map and old_m.status_type == "finished" and new_map[sig].status_type != "finished":
                    new_map[sig] = old_m
            self._tracked = new_map

        if self.logo_manager:
            live_and_up = [m for m in new_map.values() if m.status_type in ("inprogress", "interrupted")] + sorted(
                [m for m in new_map.values() if m.status_type == "notstarted" and m.start_ts > 0],
                key=lambda x: x.start_ts,
            )[:12]
            tids = [tid for m in live_and_up for tid in (m.home_id, m.away_id) if tid]
            self.logo_manager.prefetch_teams(tids)

        self._save_cached_schedule()
        log.info("Sofascore schedule synced: %d unique matches.", len(new_map))
        return True

    def _sync_schedule(self, follows: list[dict[str, Any]], settings: dict[str, Any] | None = None) -> None:
        settings = settings or self.storage.get_settings()
        chain = self._get_provider_chain(settings)
        prio_map = self._prio_map(settings)
        locked = len(chain) == 1

        log.info("Syncing fixture schedule for %d active follows (chain: %s)...", len(follows), " -> ".join(chain))
        self._set_status(f"Syncing {len(follows)} follows...")

        for idx, prov in enumerate(chain):
            if prov == "sofascore":
                if self._sync_sofascore_only(follows, prio_map):
                    return
                if locked:
                    self._active_mode = "sofascore"
                    self._active_label = "Sofascore"
                    log.warning("Sofascore locked and unavailable/blocked; preserving cached schedule.")
                    return
            else:
                # Run remaining non-sofascore providers in priority order cleanly
                rem_backups = [p for p in chain[idx:] if p != "sofascore"]
                if rem_backups:
                    self._active_mode = rem_backups[0] if (locked or idx == 0) else "failover"
                    self._sync_backup_chain(rem_backups, follows, prio_map, locked_mode=locked)
                    return

    def _merge_live_feed(
        self,
        live_feed: list[MatchSummary],
        follows: list[dict[str, Any]],
        prio_map: dict[str, int] | None = None,
    ) -> set[str]:
        pmap = prio_map or {p: idx for idx, p in enumerate(DEFAULT_CHAIN)}
        changed: set[str] = set()
        with self._state_lock:
            for m in live_feed:
                if not self._match_follows(m, follows):
                    continue
                sig = cross_provider_match_sig(m)
                prev = self._tracked.get(sig)
                if prev is not None and prev.provider != m.provider:
                    p_new = pmap.get(m.provider, 9)
                    p_old = pmap.get(prev.provider, 9)
                    prev_blocked = (
                        (prev.provider == "sofascore" and self.sofascore.is_blocked())
                        or (prev.provider == "fotmob" and self.fotmob.is_blocked())
                    )
                    if p_old < p_new and not prev_blocked:
                        continue
                if (
                    prev is None
                    or prev.status_type != m.status_type
                    or prev.status_desc != m.status_desc
                    or prev.home_score != m.home_score
                    or prev.away_score != m.away_score
                ):
                    changed.add(sig)
                self._tracked[sig] = m
        return changed

    def _match_follows(self, m: MatchSummary, follows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        matched: list[dict[str, Any]] = []
        hn = norm_team_key(m.home_name)
        an = norm_team_key(m.away_name)
        for f in follows:
            src_pin = str(f.get("source_provider") or "auto").lower()
            if src_pin == "sofascore" and m.provider != "sofascore":
                continue
            if src_pin == "fotmob" and m.provider not in ("fotmob", "espn"):
                continue
            if m.provider == "cricbuzz":
                if self.cricbuzz.matches_follow(m, f):
                    matched.append(f)
                continue
            etype = f["entity_type"]
            eid = str(f["entity_id"])
            if etype == "match" and eid == m.match_id:
                matched.append(f)
            elif etype == "team":
                if m.provider == "sofascore" and eid in (m.home_id, m.away_id):
                    matched.append(f)
                elif m.provider == "fotmob" and f.get("provider") == "fotmob" and f"fm_{eid}" in (m.home_id, m.away_id):
                    matched.append(f)
                elif m.provider in ("espn", "fotmob") and m.sport == f.get("sport"):
                    eff_name = follow_effective_name(f)
                    eff_l = f"{eff_name} {f.get('subtitle') or ''}".lower()
                    want_women = ("women" in eff_l) or ("female" in eff_l)
                    want_res = any(k in eff_l for k in ("reserve", " u21", " b team"))
                    match_l = f"{m.home_name} {m.away_name} {m.league_name}".lower()
                    if want_women != ("women" in match_l or "(w)" in match_l):
                        continue
                    if want_res != any(k in match_l for k in ("reserve", " u21", " b ")):
                        continue
                    fn = norm_team_key(eff_name)
                    if fn and (fn == hn or fn == an or (len(fn) >= 5 and (fn in hn or fn in an))):
                        matched.append(f)
            elif etype == "league":
                if eid == m.league_id:
                    matched.append(f)
                elif m.provider == "fotmob":
                    mapped_fm = (KNOWN_SOFASCORE_TO_FOTMOB_LEAGUES.get(eid) or ("", ""))[0]
                    mapped_ss = FOTMOB_TO_SOFASCORE_LEAGUES.get(m.league_id, "")
                    if (mapped_fm and mapped_fm == m.league_id) or (mapped_ss and mapped_ss == eid):
                        matched.append(f)
        return matched

    def _poll_single_match(
        self,
        match: MatchSummary,
        follows: list[dict[str, Any]],
        settings: dict[str, Any],
        prev_state: dict[str, Any] | None = None,
    ) -> None:
        matched_follows = self._match_follows(match, follows)
        if not matched_follows:
            return

        if prev_state is None:
            prev_state = self.storage.get_snapshot(match.provider, match.match_id)

        if match.provider == "espn":
            details = self.espn.fetch_match_details(match)
        elif match.provider == "fotmob":
            details = self.fotmob.fetch_match_details(match)
        elif match.provider == "cricbuzz":
            details = self.cricbuzz.fetch_match_details(match)
        else:
            skip_lineups = bool(prev_state and (prev_state.get("lineups_done") or prev_state.get("toss_done")))
            details = self.sofascore.fetch_match_details(match, skip_lineups=skip_lineups)
            ev_raw = details.get("event")
            if isinstance(ev_raw, dict):
                updated = self.sofascore.parse_event(ev_raw, match.sport)
                with self._state_lock:
                    self._tracked[cross_provider_match_sig(updated)] = updated
                match = updated

        if not details:
            return

        events, next_state = diff_match_events(match, details, prev_state)
        self.storage.save_snapshot(match.provider, match.match_id, match.sport, next_state)
        if match.provider in ("fotmob", "cricbuzz"):
            match.status_type = str(next_state.get("status_type") or match.status_type)
            match.status_desc = str(next_state.get("status_desc") or match.status_desc)
            match.minute_display = str(next_state.get("minute_display") or match.status_desc)
            match.home_score = str(next_state.get("home_score") if next_state.get("home_score") is not None else match.home_score)
            match.away_score = str(next_state.get("away_score") if next_state.get("away_score") is not None else match.away_score)
            with self._state_lock:
                self._tracked[cross_provider_match_sig(match)] = match

        for ev in events:
            self._dispatch_event(ev, matched_follows, settings)

    def _dispatch_event(
        self,
        ev: MatchEvent,
        matched_follows: list[dict[str, Any]],
        settings: dict[str, Any],
    ) -> None:
        mute_until = int(settings.get("mute_until", 0) or 0)
        if mute_until == -1 or (mute_until > 0 and time.time() < mute_until):
            return

        if not resolve_toggle_for_follows(ev.toggle_key, settings["notify_prefs"], matched_follows):
            return

        # Atomic SQLite cross-provider deduplication: guarantees zero duplicate toasts
        if not self.storage.mark_event_seen(ev.dedupe_key, ev.provider, ev.match_id, ev.toggle_key):
            return

        sound = False if ev.silent_update else bool(settings.get("sound_enabled", True))
        sound_id = (settings.get("event_sounds") or {}).get(ev.toggle_key, "win_default")
        volume = int(settings.get("sound_volume", 40))
        self.notifier.send(
            title=ev.title,
            body=ev.body,
            attribution=ev.attribution,
            launch_url=ev.launch_url,
            sound=sound,
            sound_id=sound_id,
            volume=volume,
            scenario="default",
            tag=ev.toast_tag,
            group=ev.toast_group,
        )

    def _check_pre_kickoff_reminders(
        self,
        tracked_list: list[MatchSummary],
        follows: list[dict[str, Any]],
        settings: dict[str, Any],
        now: float,
    ) -> None:
        for m in tracked_list:
            if m.status_type != "notstarted" or m.start_ts <= 0:
                continue
            delta = m.start_ts - now
            if not (60 <= delta <= 16 * 60):
                continue
            matched = self._match_follows(m, follows)
            if not matched:
                continue
            mins_left = max(1, int(round(delta / 60)))
            x_sig = cross_provider_match_sig(m)
            dt_str = datetime.fromtimestamp(m.start_ts).strftime("%H:%M")
            ev = MatchEvent(
                dedupe_key=f"{x_sig}:pre_15m",
                provider=m.provider,
                match_id=m.match_id,
                sport=m.sport,
                toggle_key="fb_pre_kickoff",
                title=f"Starting in {mins_left} min: {m.home_name} vs {m.away_name}" if m.away_name else f"Starting in {mins_left} min: {m.home_name}",
                body=f"Kick-off at {dt_str} • {m.league_name}",
                attribution=f"{m.league_name} • {m.provider.title()}" if m.league_name else m.provider.title(),
                launch_url=m.url,
            )
            self._dispatch_event(ev, matched, settings)

    def _check_morning_digest(self, tracked_list: list[MatchSummary], settings: dict[str, Any]) -> None:
        prefs = settings.get("notify_prefs") or {}
        if not prefs.get("digest_enabled", True):
            return
        mute_until = int(settings.get("mute_until", 0) or 0)
        if mute_until == -1 or (mute_until > 0 and time.time() < mute_until):
            return
        now_dt = datetime.now()
        digest_hour = int(settings.get("digest_hour", 9))
        if now_dt.hour < digest_hour:
            return
        today = now_dt.date()
        today_str = today.isoformat()
        dedupe_key = f"digest:{today_str}"
        if self.storage.is_event_seen(dedupe_key):
            return

        todays = sorted(
            [
                m for m in tracked_list
                if m.start_ts > 0
                and datetime.fromtimestamp(m.start_ts).date() == today
                and m.status_type in ("notstarted", "inprogress")
            ],
            key=lambda x: x.start_ts,
        )
        if not todays:
            return

        if not self.storage.mark_event_seen(dedupe_key, "sofascore", "digest", "digest_enabled"):
            return

        lines = []
        for m in todays[:3]:
            t_str = datetime.fromtimestamp(m.start_ts).strftime("%H:%M")
            vs_txt = f"{m.home_name} vs {m.away_name}" if m.away_name else m.home_name
            lines.append(f"{t_str} • {vs_txt}")
        if len(todays) > 3:
            lines.append(f"+ {len(todays) - 3} more matches today")

        sound = bool(settings.get("sound_enabled", True))
        sound_id = (settings.get("event_sounds") or {}).get("digest_enabled", "soft_ping")
        volume = int(settings.get("sound_volume", 40))
        self.notifier.send(
            title=f"Today's Matchday ({len(todays)} matches)",
            body="\n".join(lines),
            attribution="Matchday Morning Digest",
            launch_url=todays[0].url,
            sound=sound,
            sound_id=sound_id,
            volume=volume,
        )

    def _compute_next_sleep(self, settings: dict[str, Any]) -> float:
        now = time.time()
        with self._state_lock:
            matches = list(self._tracked.values())

        live = [m for m in matches if m.status_type in ("inprogress", "interrupted")]
        stumps = [m for m in matches if m.status_type == "stumps"]
        upcoming = sorted(
            [m for m in matches if m.status_type == "notstarted" and m.start_ts > now - 3600],
            key=lambda x: x.start_ts,
        )

        mode_tag = ""
        if self._active_mode == "failover":
            mode_tag = f" [{self._active_label} Failover]"
        elif self._active_mode in ("fotmob", "espn"):
            mode_tag = f" [{self._active_label}]"

        if live:
            lead = live[0]
            score_txt = lead.display_scoreline
            extra = f" (+{len(live) - 1} more)" if len(live) > 1 else ""
            self._set_status(f"LIVE ({lead.minute_display}): {score_txt}{extra}{mode_tag}")
            for lm in live:
                snap = self.storage.get_snapshot(lm.provider, lm.match_id) or {}
                if snap.get("pending_goals"):
                    return 3.0 if self._active_mode != "sofascore" else 8.0
            base = float(settings.get("poll_interval_sec", 5))
            if self._active_mode == "sofascore":
                base = max(15.0, base)
                return base + random.uniform(0.5, 2.5)
            return base + random.uniform(0.05, 0.35)

        if upcoming:
            nxt = upcoming[0]
            delta = nxt.start_ts - now
            dt_str = datetime.fromtimestamp(nxt.start_ts).strftime("%H:%M")
            self._set_status(f"Next: {nxt.home_name} vs {nxt.away_name} @ {dt_str}{mode_tag}")
            cap = 180.0 if stumps else 1800.0
            if delta <= 5 * 60:
                base = float(settings.get("poll_interval_sec", 10))
                if self._active_mode == "sofascore":
                    base = max(15.0, base)
                return base + random.uniform(0.5, 2.0)
            if delta <= 16 * 60:
                return min(120.0, max(15.0, delta - 5 * 60))
            if delta <= 65 * 60:
                return min(cap, max(15.0, delta - 15 * 60))
            return min(cap, max(30.0, delta - 60 * 60))

        if stumps:
            lead = stumps[0]
            self._set_status(f"Stumps: {lead.display_scoreline}{mode_tag}")
            return 180.0

        if self.sofascore.is_blocked():
            mins = max(1, (self.sofascore.backoff_remaining() + 59) // 60)
            self._set_status(f"Sofascore 403 cooldown ({mins}m) • Failover idle")
            return 300.0

        self._set_status("Idle: No upcoming matches in next 7 days")
        return 1800.0
