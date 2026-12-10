"""Sofascore multi-sport provider using curl_cffi TLS Chrome impersonation."""

from __future__ import annotations

import logging
import threading
import time
from typing import Any
from urllib.parse import quote

from curl_cffi import requests

from app.providers.base import BaseProvider, MatchSummary, SearchResult

log = logging.getLogger(__name__)

BASE_URL = "https://www.sofascore.com"
API_BASE = f"{BASE_URL}/api/v1"

HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": f"{BASE_URL}/",
    "Origin": BASE_URL,
}

SUPPORTED_SPORTS = ("football", "cricket", "motorsport")


def _norm_sport(raw_sport: Any) -> str:
    if isinstance(raw_sport, dict):
        slug = str(raw_sport.get("slug") or raw_sport.get("name") or "football").lower()
    else:
        slug = str(raw_sport or "football").lower()
    if "cricket" in slug:
        return "cricket"
    if "motor" in slug or "formula" in slug or "f1" in slug:
        return "motorsport"
    if "football" in slug or "soccer" in slug:
        return "football"
    return slug


def _format_cricket_score(score_obj: dict[str, Any] | None) -> str:
    if not isinstance(score_obj, dict) or not score_obj:
        return ""
    innings = score_obj.get("innings")
    if isinstance(innings, dict) and innings:
        parts: list[str] = []
        for k in sorted(innings.keys()):
            inn = innings[k]
            if not isinstance(inn, dict):
                continue
            runs = inn.get("score")
            wkts = inn.get("wickets")
            overs = inn.get("overs")
            if runs is None:
                continue
            s = f"{runs}/{wkts}" if wkts is not None else f"{runs}"
            if overs is not None:
                s += f" ({overs})"
            parts.append(s)
        if parts:
            return " & ".join(parts)
    cur = score_obj.get("display") if score_obj.get("display") is not None else score_obj.get("current")
    return "" if cur is None else str(cur)


def _format_football_score(score_obj: dict[str, Any] | None) -> str:
    if not isinstance(score_obj, dict) or not score_obj:
        return ""
    val = score_obj.get("current")
    if val is None:
        val = score_obj.get("display")
    return "" if val is None else str(val)


def _event_url(ev: dict[str, Any]) -> str:
    slug = ev.get("slug") or "event"
    custom_id = ev.get("customId") or ""
    eid = ev.get("id")
    if custom_id:
        return f"{BASE_URL}/{slug}/{custom_id}#id:{eid}"
    return f"{BASE_URL}/event/{eid}"


class SofascoreProvider(BaseProvider):
    """Multi-sport provider backed by Sofascore's internal JSON endpoints."""

    name = "sofascore"

    def __init__(self, storage: Any = None) -> None:
        self._storage = storage
        self._local = threading.local()
        self._sessions_lock = threading.Lock()
        self._thread_sessions: dict[int, requests.Session] = {}
        self._season_cache: dict[str, list[Any]] = {}  # league_id -> [fetched_ts, season_id]
        if storage:
            saved_sc = storage.get_kv("sofascore_seasons", {})
            if isinstance(saved_sc, dict):
                self._season_cache = saved_sc
        self._team_league_cache: dict[str, str] = {}
        self._etags: dict[str, str] = {}
        self._backoff_until: float = 0.0

    def is_blocked(self) -> bool:
        return time.time() < self._backoff_until

    def backoff_remaining(self) -> int:
        return max(0, int(self._backoff_until - time.time()))

    def _get_session(self) -> requests.Session:
        sess = getattr(self._local, "session", None)
        if sess is None:
            sess = requests.Session(impersonate="chrome")
            self._local.session = sess
            tid = threading.get_ident()
            with self._sessions_lock:
                self._thread_sessions[tid] = sess
        return sess

    def close_current_thread_session(self) -> None:
        """Close the curl_cffi session belonging to the current worker thread."""
        sess = getattr(self._local, "session", None)
        if sess is not None:
            self._local.session = None
            tid = threading.get_ident()
            with self._sessions_lock:
                self._thread_sessions.pop(tid, None)
            try:
                sess.close()
            except Exception:
                pass

    def close_extra_sessions(self) -> None:
        """Clear any stale session references from finished threads."""
        cur_tid = threading.get_ident()
        with self._sessions_lock:
            self._thread_sessions = {
                tid: s for tid, s in self._thread_sessions.items() if tid == cur_tid
            }

    def _get_json_status(self, path: str, use_etag: bool = False) -> tuple[int, dict[str, Any] | None]:
        now = time.time()
        if now < self._backoff_until:
            return 429, None

        url = f"{API_BASE}{path}"
        headers = dict(HEADERS)
        if use_etag and url in self._etags:
            headers["If-None-Match"] = self._etags[url]

        try:
            resp = self._get_session().get(url, headers=headers, timeout=15)
        except Exception as exc:
            log.warning("Sofascore network error on %s: %s", path, exc)
            return 0, None

        if resp.status_code == 304:
            return 304, None
        if resp.status_code in (403, 429):
            if time.time() >= self._backoff_until:
                log.warning("Sofascore rate/block status %s on %s; cooling down 15m", resp.status_code, path)
            self._backoff_until = time.time() + 900
            return resp.status_code, None
        if resp.status_code != 200:
            log.debug("Sofascore HTTP %s on %s", resp.status_code, path)
            return resp.status_code, None

        etag = resp.headers.get("etag")
        if etag:
            self._etags[url] = etag
        try:
            return 200, resp.json()
        except Exception:
            return 200, None

    def _get_json(self, path: str, use_etag: bool = False) -> dict[str, Any] | None:
        _, data = self._get_json_status(path, use_etag=use_etag)
        return data

    def parse_event(self, ev: dict[str, Any], sport_hint: str = "") -> MatchSummary:
        tournament = ev.get("tournament") or {}
        ut = tournament.get("uniqueTournament") or {}
        cat = tournament.get("category") or {}
        sport = _norm_sport(ut.get("sport") or cat.get("sport") or sport_hint or "football")

        home = ev.get("homeTeam") or {}
        away = ev.get("awayTeam") or {}
        status = ev.get("status") or {}
        status_type = str(status.get("type") or "notstarted").lower()
        status_desc = str(status.get("description") or status_type)

        if sport == "cricket":
            hs = _format_cricket_score(ev.get("homeScore"))
            aws = _format_cricket_score(ev.get("awayScore"))
        else:
            hs = _format_football_score(ev.get("homeScore"))
            aws = _format_football_score(ev.get("awayScore"))

        minute_disp = status_desc
        tp = ev.get("time") or {}
        if sport == "football" and status_type == "inprogress" and isinstance(tp, dict):
            # Sofascore provides period start timestamp in `time.currentPeriodStartTimestamp`
            p_start = tp.get("currentPeriodStartTimestamp")
            initial = int(tp.get("initial") or 0)
            if p_start:
                elapsed = max(0, int(time.time()) - int(p_start))
                minute = (initial // 60) + (elapsed // 60) + 1
                minute_disp = f"{minute}'"

        league_id = str(ut.get("id") or tournament.get("id") or "")
        league_name = str(ut.get("name") or tournament.get("name") or "")

        return MatchSummary(
            provider=self.name,
            match_id=str(ev.get("id")),
            sport=sport,
            league_id=league_id,
            league_name=league_name,
            home_id=str(home.get("id") or ""),
            home_name=str(home.get("name") or ev.get("name") or "Home"),
            away_id=str(away.get("id") or ""),
            away_name=str(away.get("name") or ""),
            start_ts=int(ev.get("startTimestamp") or 0),
            status_type=status_type,
            status_desc=status_desc,
            home_score=hs,
            away_score=aws,
            minute_display=minute_disp,
            url=_event_url(ev),
            slug=str(ev.get("slug") or ""),
        )

    def search(self, query: str, sport: str = "all") -> list[SearchResult]:
        q = query.strip()
        if not q:
            return []
        data = self._get_json(f"/search/all?q={quote(q)}")
        if not data:
            return []

        results: list[SearchResult] = []
        for item in data.get("results", []):
            rtype = item.get("type")
            ent = item.get("entity") or {}
            if not ent:
                continue

            if rtype == "team":
                sp = _norm_sport(ent.get("sport"))
                if sport != "all" and sp != sport:
                    continue
                tid = str(ent.get("id"))
                country = (ent.get("country") or {}).get("name") or ""
                gender = str(ent.get("gender") or "").upper()
                gender_lbl = "Women" if gender == "F" else ("Men" if gender == "M" else "")
                fans = int(ent.get("userCount") or 0)
                fans_lbl = f"{fans/1000:.1f}k fans" if fans >= 1000 else (f"{fans} fans" if fans > 0 else "")

                # Enrich top few team hits with primary league name for unmistakable selection
                league_lbl = self._team_league_cache.get(tid, "")
                if not league_lbl and len([r for r in results if r.entity_type == "team"]) < 6:
                    tdata = self._get_json(f"/team/{tid}")
                    t_obj = (tdata or {}).get("team") or {}
                    league_lbl = str(
                        (t_obj.get("primaryUniqueTournament") or {}).get("name")
                        or (t_obj.get("tournament") or {}).get("name")
                        or ""
                    )
                    if league_lbl:
                        self._team_league_cache[tid] = league_lbl

                parts = [p for p in (gender_lbl, league_lbl, country, fans_lbl) if p]
                results.append(
                    SearchResult(
                        provider=self.name,
                        entity_type="team",
                        entity_id=tid,
                        sport=sp,
                        name=str(ent.get("name") or ""),
                        slug=str(ent.get("slug") or ""),
                        subtitle=" • ".join(parts) if parts else f"{sp.title()} Team",
                        url=f"{BASE_URL}/team/{ent.get('slug', 'team')}/{tid}",
                    )
                )
            elif rtype in ("uniqueTournament", "tournament"):
                cat = ent.get("category") or {}
                sp = _norm_sport(ent.get("sport") or cat.get("sport"))
                if sport != "all" and sp != sport:
                    continue
                cat_name = cat.get("name") or ""
                results.append(
                    SearchResult(
                        provider=self.name,
                        entity_type="league",
                        entity_id=str(ent.get("id")),
                        sport=sp,
                        name=str(ent.get("name") or ""),
                        slug=str(ent.get("slug") or ""),
                        subtitle=f"{sp.title()} League" + (f" • {cat_name}" if cat_name else ""),
                        url=f"{BASE_URL}/tournament/{sp}/{cat.get('slug', 'intl')}/{ent.get('slug', 'league')}/{ent.get('id')}",
                    )
                )
            elif rtype == "event":
                t = ent.get("tournament") or {}
                ut = t.get("uniqueTournament") or {}
                sp = _norm_sport(ut.get("sport") or (t.get("category") or {}).get("sport"))
                if sport != "all" and sp != sport:
                    continue
                home = (ent.get("homeTeam") or {}).get("name") or ""
                away = (ent.get("awayTeam") or {}).get("name") or ""
                title = f"{home} vs {away}".strip() if (home and away) else str(ent.get("name") or "Match")
                results.append(
                    SearchResult(
                        provider=self.name,
                        entity_type="match",
                        entity_id=str(ent.get("id")),
                        sport=sp,
                        name=title,
                        slug=str(ent.get("slug") or ""),
                        subtitle=str(ut.get("name") or t.get("name") or sp.title()),
                        url=_event_url(ent),
                    )
                )
            if len(results) >= 25:
                break
        return results

    def fetch_daily_schedule(self, date_str: str, sports: set[str]) -> list[MatchSummary]:
        # Sofascore live endpoint covers currently active games across all tournaments.
        # Team & league fixtures are fetched via fetch_team_upcoming / fetch_league_upcoming.
        out: list[MatchSummary] = []
        for sp in sports:
            data = self._get_json(f"/sport/{sp}/scheduled-events/{date_str}")
            if data and isinstance(data.get("events"), list):
                for ev in data["events"]:
                    out.append(self.parse_event(ev, sp))
        return out

    def fetch_team_upcoming(self, team_id: str, sport_hint: str = "football", include_last: bool = False) -> list[MatchSummary]:
        events: list[MatchSummary] = []
        suffixes = ("next/0", "last/0") if include_last else ("next/0",)
        for suffix in suffixes:
            data = self._get_json(f"/team/{team_id}/events/{suffix}")
            if not data or not isinstance(data.get("events"), list):
                continue
            subset = data["events"][:10] if suffix == "next/0" else data["events"][-3:]
            for ev in subset:
                events.append(self.parse_event(ev, sport_hint))
        return events

    def fetch_league_upcoming(self, league_id: str, sport_hint: str = "football", include_last: bool = False) -> list[MatchSummary]:
        now = time.time()
        cached = self._season_cache.get(league_id)
        season_id = ""
        if cached and len(cached) == 2 and now - cached[0] < 24 * 3600:
            season_id = str(cached[1])
        else:
            sdata = self._get_json(f"/unique-tournament/{league_id}/seasons")
            if sdata and sdata.get("seasons"):
                season_id = str(sdata["seasons"][0].get("id") or "")
                if season_id:
                    self._season_cache[league_id] = [int(now), season_id]
                    if self._storage:
                        self._storage.set_kv("sofascore_seasons", self._season_cache)

        if not season_id:
            return []

        events: list[MatchSummary] = []
        suffixes = ("next/0", "last/0") if include_last else ("next/0",)
        for suffix in suffixes:
            data = self._get_json(f"/unique-tournament/{league_id}/season/{season_id}/events/{suffix}")
            if not data or not isinstance(data.get("events"), list):
                continue
            subset = data["events"][:15] if suffix == "next/0" else data["events"][-5:]
            for ev in subset:
                events.append(self.parse_event(ev, sport_hint))
        return events

    def fetch_single_match(self, match_id: str, sport_hint: str = "football") -> MatchSummary | None:
        data = self._get_json(f"/event/{match_id}")
        if not data or not isinstance(data.get("event"), dict):
            return None
        return self.parse_event(data["event"], sport_hint)

    def fetch_team_info(self, team_id: str) -> SearchResult | None:
        data = self._get_json(f"/team/{team_id}")
        team = (data or {}).get("team")
        if not isinstance(team, dict):
            return None
        sp = _norm_sport(team.get("sport"))
        country = (team.get("country") or {}).get("name") or ""
        return SearchResult(
            provider=self.name,
            entity_type="team",
            entity_id=str(team.get("id") or team_id),
            sport=sp,
            name=str(team.get("name") or f"Team {team_id}"),
            slug=str(team.get("slug") or ""),
            subtitle=f"{sp.title()} Team" + (f" • {country}" if country else ""),
            url=f"{BASE_URL}/team/{team.get('slug', 'team')}/{team_id}",
        )

    def fetch_league_info(self, league_id: str) -> SearchResult | None:
        data = self._get_json(f"/unique-tournament/{league_id}")
        ut = (data or {}).get("uniqueTournament")
        if not isinstance(ut, dict):
            return None
        cat = ut.get("category") or {}
        sp = _norm_sport(ut.get("sport") or cat.get("sport"))
        cat_name = cat.get("name") or ""
        return SearchResult(
            provider=self.name,
            entity_type="league",
            entity_id=str(ut.get("id") or league_id),
            sport=sp,
            name=str(ut.get("name") or f"League {league_id}"),
            slug=str(ut.get("slug") or ""),
            subtitle=f"{sp.title()} League" + (f" • {cat_name}" if cat_name else ""),
            url=f"{BASE_URL}/tournament/{sp}/{cat.get('slug', 'intl')}/{ut.get('slug', 'league')}/{league_id}",
        )

    def fetch_live_matches_fast(self, sports: set[str], use_etag: bool = True) -> tuple[bool, list[MatchSummary]]:
        """Fetch live matches with ETag support. Returns (any_changed, matches)."""
        out: list[MatchSummary] = []
        any_changed = False
        for sp in sports:
            code, data = self._get_json_status(f"/sport/{sp}/events/live", use_etag=use_etag)
            if code == 200 and data and isinstance(data.get("events"), list):
                any_changed = True
                for ev in data["events"]:
                    out.append(self.parse_event(ev, sp))
        return any_changed, out

    def fetch_live_matches(self, sports: set[str]) -> list[MatchSummary]:
        _, out = self.fetch_live_matches_fast(sports, use_etag=False)
        return out

    def fetch_match_details(self, match: MatchSummary, skip_lineups: bool = False) -> dict[str, Any]:
        details: dict[str, Any] = {}
        ev_data = self._get_json(f"/event/{match.match_id}")
        if ev_data and isinstance(ev_data.get("event"), dict):
            details["event"] = ev_data["event"]

        if match.sport == "cricket":
            inn = self._get_json(f"/event/{match.match_id}/innings")
            if inn and isinstance(inn.get("innings"), list):
                details["innings"] = inn["innings"]
            if not skip_lineups:
                lineups = self._get_json(f"/event/{match.match_id}/lineups")
                if lineups:
                    details["lineups"] = lineups
        elif match.sport == "football":
            inc = self._get_json(f"/event/{match.match_id}/incidents")
            if inc and isinstance(inc.get("incidents"), list):
                details["incidents"] = inc["incidents"]
            if not skip_lineups and match.status_type in ("notstarted", "inprogress"):
                lineups = self._get_json(f"/event/{match.match_id}/lineups")
                if lineups:
                    details["lineups"] = lineups
        return details
