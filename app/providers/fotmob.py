"""FotMob primary football provider: keep-alive gzip HTTPS + _next/data JSON + Search."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import gzip
import http.client
import json
import logging
import re
import threading
import time
from typing import Any
from urllib.parse import quote, urlparse

from app.providers.base import MatchSummary, SearchResult

log = logging.getLogger(__name__)

HOST = "www.fotmob.com"
BASE_URL = f"https://{HOST}"
NEXT_DATA_RE = re.compile(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.DOTALL)

_BASE_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept-Language": "en-US,en;q=0.9",
    "Accept-Encoding": "gzip",
    "Referer": f"{BASE_URL}/",
    "Connection": "keep-alive",
}
HTML_HEADERS = {**_BASE_HEADERS, "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8", "Cache-Control": "no-cache"}
JSON_HEADERS = {**_BASE_HEADERS, "Accept": "application/json, text/plain, */*", "Cache-Control": "no-cache"}

# Known Sofascore -> FotMob IDs for instant zero-lookup mapping
KNOWN_SOFASCORE_TO_FOTMOB_LEAGUES: dict[str, tuple[str, str]] = {
    "7": ("42", "champions-league"),
    "679": ("73", "europa-league"),
    "17015": ("10216", "europa-conference-league"),
    "10783": ("9806", "uefa-nations-league"),
    "1900": ("9478", "indian-super-league"),
    "17": ("47", "premier-league"),
    "8": ("87", "laliga"),
    "23": ("55", "serie-a"),
    "35": ("54", "bundesliga"),
    "34": ("53", "ligue-1"),
    "11165": ("9478", "indian-super-league"),
}
FOTMOB_TO_SOFASCORE_LEAGUES: dict[str, str] = {v[0]: k for k, v in KNOWN_SOFASCORE_TO_FOTMOB_LEAGUES.items()}


def _parse_iso_ts(utc_str: str | None) -> int:
    if not utc_str:
        return 0
    try:
        dt = datetime.fromisoformat(str(utc_str).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except ValueError:
        return 0


def _slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-") or "overview"


def _strip_bidi(s: str) -> str:
    return (s or "").replace("\u200e", "").replace("\u200f", "").strip()


class FotMobProvider:
    """Fast keep-alive FotMob football provider via _next/data JSON + search suggest."""

    name = "fotmob"

    def __init__(self, storage: Any = None) -> None:
        self._storage = storage
        self._local = threading.local()
        self._id_lock = threading.Lock()
        self._backoff_until: float = 0.0
        self._build_id: str = ""
        self._match_url_cache: dict[str, str] = {}
        self._id_map: dict[str, tuple[str, str]] = {}
        self.last_logo_urls: dict[str, str] = {}
        if storage:
            saved = storage.get_kv("fotmob_id_map", {})
            if isinstance(saved, dict):
                self._id_map = {k: (str(v[0]), str(v[1])) for k, v in saved.items() if isinstance(v, list) and len(v) == 2}

    def _get_conn(self, force_new: bool = False) -> http.client.HTTPSConnection:
        conn: http.client.HTTPSConnection | None = getattr(self._local, "conn", None)
        if force_new and conn is not None:
            try:
                conn.close()
            except Exception:
                pass
            conn = None
        if conn is None:
            conn = http.client.HTTPSConnection(HOST, timeout=7)
            self._local.conn = conn
        return conn

    def _http_get(self, path: str, headers: dict[str, str]) -> tuple[int, bytes]:
        """Thread-local keep-alive GET with automatic gzip decode and one fast reconnect."""
        for attempt in range(2):
            conn = self._get_conn(force_new=(attempt > 0))
            try:
                conn.request("GET", path, headers=headers)
                resp = conn.getresponse()
                raw = resp.read()
                if resp.getheader("Content-Encoding", "").lower() == "gzip" or raw[:2] == b"\x1f\x8b":
                    try:
                        raw = gzip.decompress(raw)
                    except Exception:
                        pass
                return resp.status, raw
            except (http.client.HTTPException, OSError, TimeoutError) as exc:
                self._get_conn(force_new=True)
                if attempt == 1:
                    log.debug("FotMob HTTP error on %s: %s", path, exc)
                    return 0, b""
        return 0, b""

    def is_blocked(self) -> bool:
        return time.time() < self._backoff_until

    def _ensure_build_id(self) -> str:
        if self._build_id:
            return self._build_id
        self._get_next_data("/leagues/42/overview/champions-league")
        return self._build_id

    def _get_next_json(self, clean_path: str) -> dict[str, Any] | None:
        """Fast cache-busted Next.js _next/data JSON route."""
        bid = self._build_id
        if not bid or self.is_blocked():
            return None
        path = f"/_next/data/{bid}{clean_path}.json?_={int(time.time() * 1000)}"
        status, raw = self._http_get(path, JSON_HEADERS)
        if status in (403, 429):
            self._backoff_until = time.time() + 120
            return None
        if status == 404:
            self._build_id = ""
            return None
        if status != 200 or not raw:
            return None
        try:
            return json.loads(raw.decode("utf-8", errors="ignore")).get("pageProps") or None
        except Exception:
            return None

    def _get_next_data(self, path: str) -> dict[str, Any] | None:
        if self.is_blocked():
            return None
        clean_p = path.split("#", 1)[0]
        sep = "&" if "?" in clean_p else "?"
        status, raw = self._http_get(f"{clean_p}{sep}_={int(time.time() * 1000)}", HTML_HEADERS)
        if status in (403, 429):
            self._backoff_until = time.time() + 120
            return None
        if status != 200 or not raw:
            return None
        text = raw.decode("utf-8", errors="ignore")
        m = NEXT_DATA_RE.search(text)
        if not m:
            return None
        try:
            payload = json.loads(m.group(1))
            if payload.get("buildId"):
                self._build_id = str(payload["buildId"])
            return payload.get("props", {}).get("pageProps", {})
        except json.JSONDecodeError:
            return None

    def _get_page_props(self, clean_path: str) -> dict[str, Any] | None:
        """Prefer lightweight _next/data JSON whenever buildId is known, falling back to SSR."""
        if self._build_id:
            js = self._get_next_json(clean_path)
            if js:
                return js
        return self._get_next_data(clean_path)

    def _resolve_id(
        self, entity_type: str, ss_id: str, name: str, provider: str = "sofascore", subtitle: str = ""
    ) -> tuple[str, str] | None:
        if provider == "fotmob":
            return (ss_id, _slugify(name))
        if entity_type == "league" and ss_id in KNOWN_SOFASCORE_TO_FOTMOB_LEAGUES:
            return KNOWN_SOFASCORE_TO_FOTMOB_LEAGUES[ss_id]
        key = f"{entity_type}:{ss_id}"
        combined_l = f"{name} {subtitle}".lower()
        want_women = ("women" in combined_l) or ("female" in combined_l)
        want_reserves = any(k in combined_l for k in ("reserve", " u21", " b team", " ii"))
        if key in self._id_map:
            cached_fid, cached_slug = self._id_map[key]
            # Auto-reject poisoned cache where a Women/Reserves team previously mapped to a senior men's slug
            c_l = cached_slug.lower()
            if want_women and "women" not in c_l and "-w-" not in c_l:
                with self._id_lock:
                    self._id_map.pop(key, None)
            elif want_reserves and not any(k in c_l for k in ("reserve", "u21", "-b", "-ii")):
                with self._id_lock:
                    self._id_map.pop(key, None)
            else:
                return (cached_fid, cached_slug)
        if self.is_blocked() or not name.strip():
            return None
        query_term = f"{name.strip()} Women" if (want_women and "women" not in name.lower()) else name.strip()
        status, raw = self._http_get(f"/api/data/search/suggest?term={quote(query_term)}&lang=en", JSON_HEADERS)
        if status != 200 or not raw:
            return None
        try:
            groups = json.loads(raw.decode("utf-8", errors="ignore"))
            if isinstance(groups, list):
                want_type = "league" if entity_type == "league" else "team"
                for g in groups:
                    for s in g.get("suggestions", []):
                        if s.get("type") != want_type:
                            continue
                        sname = str(s.get("name") or name)
                        slg = str(s.get("leagueName") or "")
                        cand_l = f"{sname} {slg}".lower()
                        is_cand_women = bool(s.get("isFemale")) or ("women" in cand_l) or ("(w)" in cand_l)
                        is_cand_res = any(k in cand_l for k in ("reserve", " u21", " b ", " ii"))
                        if want_women != is_cand_women:
                            continue
                        if want_reserves != is_cand_res:
                            continue
                        fid = str(s.get("id"))
                        slug = _slugify(sname)
                        with self._id_lock:
                            self._id_map[key] = (fid, slug)
                            if self._storage:
                                self._storage.set_kv("fotmob_id_map", {k: list(v) for k, v in self._id_map.items()})
                        return (fid, slug)
        except Exception:
            pass
        return None

    def search(self, query: str, sport: str = "all") -> list[SearchResult]:
        """Search FotMob for football teams and leagues."""
        q = query.strip()
        if not q or sport not in ("all", "football"):
            return []
        status, raw = self._http_get(f"/api/data/search/suggest?term={quote(q)}&lang=en", JSON_HEADERS)
        if status != 200 or not raw:
            return []
        out: list[SearchResult] = []
        try:
            groups = json.loads(raw.decode("utf-8", errors="ignore"))
        except Exception:
            return []
        if not isinstance(groups, list):
            return []
        seen: set[str] = set()
        for g in groups:
            for s in g.get("suggestions", []):
                stype = str(s.get("type") or "")
                if stype not in ("team", "league"):
                    continue
                eid = str(s.get("id") or "")
                name = str(s.get("name") or "").strip()
                if not eid or not name:
                    continue
                key = f"{stype}:{eid}"
                if key in seen:
                    continue
                seen.add(key)
                slug = _slugify(name)
                if stype == "team":
                    sub = str(s.get("leagueName") or "Football Team • FotMob")
                    url = f"{BASE_URL}/teams/{eid}/overview/{slug}"
                else:
                    sub = "Football League • FotMob"
                    url = f"{BASE_URL}/leagues/{eid}/overview/{slug}"
                out.append(SearchResult("fotmob", stype, eid, "football", name, slug, sub, url))
                if len(out) >= 12:
                    return out
        return out

    def parse_url(self, raw_url: str) -> SearchResult | None:
        """Parse a pasted fotmob.com team, league, or match URL."""
        url = raw_url.strip()
        if not url or "fotmob.com" not in url.lower():
            return None
        parsed = urlparse(url)
        path = parsed.path or ""
        m_team = re.search(r"/teams/(\d+)(?:/overview)?(?:/([^/]+))?", path)
        if m_team:
            tid = m_team.group(1)
            slug = m_team.group(2) or "overview"
            pp = self._get_page_props(f"/teams/{tid}/overview/{slug}") or {}
            tname = str((pp.get("details") or {}).get("name") or slug.replace("-", " ").title())
            return SearchResult("fotmob", "team", tid, "football", tname, slug, "Football Team • FotMob", url)
        m_league = re.search(r"/leagues/(\d+)(?:/overview)?(?:/([^/]+))?", path)
        if m_league:
            lid = m_league.group(1)
            slug = m_league.group(2) or "overview"
            pp = self._get_page_props(f"/leagues/{lid}/overview/{slug}") or {}
            lname = str((pp.get("details") or {}).get("name") or slug.replace("-", " ").title())
            return SearchResult("fotmob", "league", lid, "football", lname, slug, "Football League • FotMob", url)
        m_match = re.search(r"#(\d+)$", url)
        if m_match:
            mid = m_match.group(1)
            pp = self._get_page_props(path) or {}
            ts = (pp.get("header") or {}).get("teams") or []
            title = f"{ts[0].get('name', 'Home')} vs {ts[1].get('name', 'Away')}" if len(ts) >= 2 else f"FotMob Match {mid}"
            lname = str(((pp.get("general") or {}).get("leagueName")) or "Football")
            return SearchResult("fotmob", "match", mid, "football", title, path, lname, url)
        return None

    def _parse_fixture(self, m: dict[str, Any], league_id: str = "", league_name: str = "") -> MatchSummary:
        mid = str(m.get("id"))
        page_url = str(m.get("pageUrl") or f"/matches/match/{mid}")
        if not page_url.startswith("/"):
            page_url = "/" + page_url
        self._match_url_cache[mid] = page_url

        home = m.get("home") or {}
        away = m.get("away") or {}
        status = m.get("status") or {}

        finished = bool(status.get("finished"))
        started = bool(status.get("started"))
        cancelled = bool(status.get("cancelled"))
        stype = "postponed" if cancelled else ("finished" if finished else ("inprogress" if started else "notstarted"))
        reason = status.get("reason") or {}
        live_time = status.get("liveTime") or {}
        sdesc = _strip_bidi(str(live_time.get("short") or reason.get("short") or stype))

        hs, aws = "", ""
        score_str = status.get("scoreStr")
        if isinstance(score_str, str) and "-" in score_str:
            parts = [p.strip() for p in score_str.split("-", 1)]
            if len(parts) == 2:
                hs, aws = parts[0], parts[1]
        elif home.get("score") is not None and away.get("score") is not None and (started or finished):
            hs, aws = str(home.get("score")), str(away.get("score"))

        hid_raw = str(home.get("id") or "")
        aid_raw = str(away.get("id") or "")
        hid = f"fm_{hid_raw}" if hid_raw else ""
        aid = f"fm_{aid_raw}" if aid_raw else ""
        if hid_raw:
            self.last_logo_urls[hid] = f"https://images.fotmob.com/image_resources/logo/teamlogo/{hid_raw}.png"
        if aid_raw:
            self.last_logo_urls[aid] = f"https://images.fotmob.com/image_resources/logo/teamlogo/{aid_raw}.png"

        tourn = m.get("tournament") or {}
        lid = str(league_id or tourn.get("leagueId") or m.get("leagueId") or "")
        lname = str(league_name or tourn.get("name") or m.get("leagueName") or "")
        return MatchSummary(
            provider=self.name,
            match_id=mid,
            sport="football",
            league_id=lid,
            league_name=lname,
            home_id=hid,
            home_name=str(home.get("name") or "Home"),
            away_id=aid,
            away_name=str(away.get("name") or "Away"),
            start_ts=_parse_iso_ts(status.get("utcTime")),
            status_type=stype,
            status_desc=sdesc,
            home_score=hs,
            away_score=aws,
            minute_display=sdesc,
            url=f"{BASE_URL}{page_url}",
            slug=page_url,
        )

    def fetch_matches_for_follows(self, follows: list[dict[str, Any]], max_entities: int = 25) -> list[MatchSummary]:
        """Fetch fixtures for followed football teams/leagues in parallel via lightweight JSON."""
        out: list[MatchSummary] = []
        seen: set[str] = set()
        now = time.time()

        # Bootstrap buildId once so parallel workers fetch small gzip _next/data JSON
        if not self._build_id:
            self._ensure_build_id()

        leagues_first = [f for f in follows if f.get("entity_type") == "league"] + [
            f for f in follows if f.get("entity_type") != "league"
        ]
        jobs: list[tuple[dict[str, Any], str, str, str]] = []
        for f in leagues_first:
            if f.get("sport") != "football" or self.is_blocked():
                continue
            etype = f.get("entity_type")
            if etype not in ("team", "league"):
                continue
            resolved = self._resolve_id(
                etype,
                str(f["entity_id"]),
                str(f.get("name") or ""),
                provider=str(f.get("provider") or "sofascore"),
                subtitle=str(f.get("subtitle") or ""),
            )
            if not resolved:
                continue
            fid, slug = resolved
            jobs.append((f, etype, fid, slug))
            if len(jobs) >= max_entities:
                break

        if not jobs:
            return out

        def _fetch_job(job: tuple[dict[str, Any], str, str, str]) -> list[MatchSummary]:
            f, etype, fid, slug = job
            items: list[MatchSummary] = []
            if self.is_blocked():
                return items
            if etype == "league":
                pp = self._get_page_props(f"/leagues/{fid}/overview/{slug}")
                if not pp:
                    return items
                lname = str((pp.get("details") or {}).get("name") or f.get("name") or "")
                for m in (pp.get("fixtures") or {}).get("allMatches") or []:
                    if not isinstance(m, dict) or not m.get("id"):
                        continue
                    ts = _parse_iso_ts((m.get("status") or {}).get("utcTime"))
                    if ts == 0 or (now - 12 * 3600 <= ts <= now + 7 * 86400):
                        items.append(self._parse_fixture(m, league_id=fid, league_name=lname))
            else:
                pp = self._get_page_props(f"/teams/{fid}/overview/{slug}")
                if not pp:
                    return items
                td = (pp.get("fallback") or {}).get(f"team-{fid}") or pp
                all_fx = (td.get("fixtures") or {}).get("allFixtures") or {}
                candidates = []
                if isinstance(all_fx.get("nextMatch"), dict):
                    candidates.append(all_fx["nextMatch"])
                for item in (all_fx.get("fixtures") or [])[:10]:
                    if isinstance(item, dict):
                        candidates.append(item)
                for m in candidates:
                    if not m.get("id"):
                        continue
                    ts = _parse_iso_ts((m.get("status") or {}).get("utcTime"))
                    if ts == 0 or (now - 12 * 3600 <= ts <= now + 7 * 86400):
                        items.append(self._parse_fixture(m))
            return items

        with ThreadPoolExecutor(max_workers=4) as pool:
            for res in pool.map(_fetch_job, jobs):
                for ms in res:
                    if ms.match_id not in seen:
                        seen.add(ms.match_id)
                        out.append(ms)
        return out

    def fetch_match_details(self, match: MatchSummary) -> dict[str, Any]:
        page_path = match.slug or self._match_url_cache.get(match.match_id) or f"/matches/match/{match.match_id}"
        clean_path = page_path.split("#", 1)[0]
        return self._get_page_props(clean_path) or {}
