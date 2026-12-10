"""Cricbuzz live & upcoming Cricket provider using keep-alive gzip HTTPS + official team/series catalog."""

from __future__ import annotations

from calendar import monthrange
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import gzip
import html as html_lib
import http.client
import json
import logging
import re
import threading
import time
from typing import Any
from urllib.parse import urlparse

from app.providers.base import MatchSummary, SearchResult
from app.providers.espn import transliterate_latin

log = logging.getLogger(__name__)

HOST = "www.cricbuzz.com"
BASE_URL = f"https://{HOST}"
CATALOG_TTL_SEC = 24 * 3600
WTC_ENTITY_ID = "cb_wtc"
WTC_SERIES_PATH = "/cricket-stats/points-table/test/icc-world-test-championship"
WTC_SERIES_URL = f"{BASE_URL}{WTC_SERIES_PATH}"
WTC_DEFAULT_TEAMS: dict[str, str] = {
    "2": "india",
    "3": "pakistan",
    "4": "australia",
    "5": "sri-lanka",
    "6": "bangladesh",
    "9": "england",
    "10": "west-indies",
    "11": "south-africa",
    "13": "new-zealand",
}

_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Accept-Encoding": "gzip",
    "Referer": f"{BASE_URL}/",
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
}

_CRICKET_ALIASES = {
    "kkr": "kolkataknightriders",
    "csk": "chennaisuperkings",
    "mi": "mumbaiindians",
    "rcb": "royalchallengersbengaluru",
    "royalchallengersbangalore": "royalchallengersbengaluru",
    "srh": "sunrisershyderabad",
    "rr": "rajasthanroyals",
    "dc": "delhicapitals",
    "pbks": "punjabkings",
    "lsg": "lucknowsupergiants",
    "gt": "gujarattitans",
    "ind": "india",
    "indw": "indiawomen",
    "aus": "australia",
    "ausw": "australiawomen",
    "eng": "england",
    "engw": "englandwomen",
    "nz": "newzealand",
    "sa": "southafrica",
    "saw": "southafricawomen",
    "pak": "pakistan",
    "sl": "srilanka",
    "wi": "westindies",
    "ban": "bangladesh",
    "afg": "afghanistan",
    "ipl": "indianpremierleague",
    "wpl": "womenspremierleague",
    "bbl": "bigbashleague",
    "ben": "bengal",
    "sys": "sydneysixers",
    "wtc": "iccworldtestchampionship",
    "iccwtc": "iccworldtestchampionship",
    "worldtestchampionship": "iccworldtestchampionship",
}


def norm_cricket_key(name: str) -> str:
    """Normalize Cricket team/series names across Sofascore and Cricbuzz."""
    s = transliterate_latin(name)
    for tok in ("cricket", "team"):
        s = re.sub(rf"\b{tok}\b", " ", s)
    clean = re.sub(r"[^a-z0-9]", "", s)
    return _CRICKET_ALIASES.get(clean, clean)


def _slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-") or "team"


def _extract_balanced_json(text: str, key_token: str, start_idx: int = 0) -> tuple[Any, int]:
    """Find `"key_token":{...}` or `"key_token":[...]` in unescaped RSC text and decode JSON."""
    idx = text.find(key_token, start_idx)
    if idx < 0:
        return None, -1
    colon = text.find(":", idx + len(key_token))
    if colon < 0:
        return None, -1
    i = colon + 1
    while i < len(text) and text[i] in " \t\r\n":
        i += 1
    if i >= len(text) or text[i] not in "{[":
        return None, idx + len(key_token)

    open_ch = text[i]
    close_ch = "}" if open_ch == "{" else "]"
    depth = 0
    in_str = False
    esc = False
    end = -1
    for pos in range(i, min(len(text), i + 150_000)):
        ch = text[pos]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == open_ch:
                depth += 1
            elif ch == close_ch:
                depth -= 1
                if depth == 0:
                    end = pos + 1
                    break
    if end < 0:
        return None, idx + len(key_token)
    try:
        return json.loads(text[i:end]), end
    except json.JSONDecodeError:
        return None, idx + len(key_token)


def _map_cb_state(state: str, status: str) -> str:
    st_l = (state or "").strip().lower()
    desc_l = (status or "").strip().lower()
    if any(k in st_l for k in ("complete", "result", "abandon", "no result")):
        if "abandon" in st_l or "abandon" in desc_l:
            return "postponed"
        return "finished"
    if "stumps" in st_l or "stumps" in desc_l:
        return "stumps"
    if any(k in st_l for k in ("rain", "delay", "interrupt", "wet", "bad light")):
        return "interrupted"
    if any(k in st_l for k in ("in progress", "innings break", "lunch", "tea", "live", "break")):
        return "inprogress"
    if st_l == "toss":
        return "notstarted"
    if "preview" in st_l or "upcoming" in st_l or st_l == "":
        return "notstarted"
    if any(k in desc_l for k in ("won by", "match tied", "match drawn", "no result")):
        return "finished"
    return "inprogress"


_WTC_CODE_ALIASES = {
    "aus": "australia",
    "australia": "australia",
    "ind": "india",
    "india": "india",
    "eng": "england",
    "england": "england",
    "nzl": "newzealand",
    "nz": "newzealand",
    "newzealand": "newzealand",
    "rsa": "southafrica",
    "sa": "southafrica",
    "southafrica": "southafrica",
    "pak": "pakistan",
    "pakistan": "pakistan",
    "sri": "srilanka",
    "sl": "srilanka",
    "srilanka": "srilanka",
    "ban": "bangladesh",
    "bangladesh": "bangladesh",
    "win": "westindies",
    "wi": "westindies",
    "westindies": "westindies",
}

_MONTH_NUMS = {
    "january": 1, "jan": 1, "february": 2, "feb": 2, "march": 3, "mar": 3,
    "april": 4, "apr": 4, "may": 5, "june": 6, "jun": 6, "july": 7, "jul": 7,
    "august": 8, "aug": 8, "september": 9, "sep": 9, "sept": 9,
    "october": 10, "oct": 10, "november": 11, "nov": 11, "december": 12, "dec": 12,
}


def _wtc_team_token(raw_val: str) -> str:
    txt = re.sub(r"\{\{[^|}]*\|([^}|]+)(?:\|[^}]*)?\}\}", r"\1", raw_val or "")
    tok = re.sub(r"[^a-z]", "", txt.lower())
    return _WTC_CODE_ALIASES.get(tok, tok)


def _parse_wtc_date_range(raw_date: str) -> tuple[int, int] | None:
    """Parse MediaWiki Cricket match summary date strings into (start_ts, end_ts) with day buffer."""
    s = re.sub(r"<[^>]+>|\[[^\]]*\]", " ", raw_date or "")
    s = s.replace("\u2013", "-").replace("\u2014", "-").strip()
    if not s:
        return None
    # e.g. "27 November-1 December 2026"
    m_cross = re.match(r"(\d{1,2})\s+([A-Za-z]+)\s*-\s*(\d{1,2})\s+([A-Za-z]+)\s+(\d{4})", s)
    if m_cross:
        d1, mo1, d2, mo2, yr = int(m_cross[1]), _MONTH_NUMS.get(m_cross[2].lower()), int(m_cross[3]), _MONTH_NUMS.get(m_cross[4].lower()), int(m_cross[5])
        if mo1 and mo2:
            yr1 = yr - 1 if mo1 > mo2 else yr
            t1 = int(datetime(yr1, mo1, d1, tzinfo=timezone.utc).timestamp()) - 2 * 86400
            t2 = int(datetime(yr, mo2, d2, 23, 59, tzinfo=timezone.utc).timestamp()) + 2 * 86400
            return t1, t2
    # e.g. "9-13 December 2026" or "18 June 2027"
    m_same = re.match(r"(\d{1,2})(?:\s*-\s*(\d{1,2}))?\s+([A-Za-z]+)\s+(\d{4})", s)
    if m_same:
        d1 = int(m_same[1])
        d2 = int(m_same[2] or d1)
        mo = _MONTH_NUMS.get(m_same[3].lower())
        yr = int(m_same[4])
        if mo:
            t1 = int(datetime(yr, mo, d1, tzinfo=timezone.utc).timestamp()) - 2 * 86400
            t2 = int(datetime(yr, mo, d2, 23, 59, tzinfo=timezone.utc).timestamp()) + 2 * 86400
            return t1, t2
    # e.g. "March 2027"
    m_mon = re.match(r"([A-Za-z]+)\s+(\d{4})", s)
    if m_mon:
        mo = _MONTH_NUMS.get(m_mon[1].lower())
        yr = int(m_mon[2])
        if mo:
            last_d = monthrange(yr, mo)[1]
            t1 = int(datetime(yr, mo, 1, tzinfo=timezone.utc).timestamp()) - 86400
            t2 = int(datetime(yr, mo, last_d, 23, 59, tzinfo=timezone.utc).timestamp()) + 86400
            return t1, t2
    return None


def _parse_wiki_wtc_windows(wikitext: str) -> list[list[Any]]:
    """Extract official WTC bilateral fixture windows `[pair_key, start_ts, end_ts]` from wikitext."""
    windows: list[list[Any]] = []
    for block in re.findall(r"\{\{Cricket match summary(.*?)\n[ \t]*\}\}", wikitext or "", re.S | re.I):
        d_m = re.search(r"\|\s*date\s*=\s*([^\n]+)", block)
        t1_m = re.search(r"\|\s*team1\s*=\s*([^\n]+)", block)
        t2_m = re.search(r"\|\s*team2\s*=\s*([^\n]+)", block)
        if not (d_m and t1_m and t2_m):
            continue
        dr = _parse_wtc_date_range(d_m.group(1))
        k1 = _wtc_team_token(t1_m.group(1))
        k2 = _wtc_team_token(t2_m.group(1))
        if dr and k1 and k2 and k1 != k2:
            pair = "_".join(sorted((k1, k2)))
            windows.append([pair, dr[0], dr[1]])
    return windows


def _fmt_innings_score(team_score: dict[str, Any] | None) -> tuple[str, str]:
    """Return (compact score string, latest overs string) for a Cricbuzz teamScore object."""
    if not isinstance(team_score, dict):
        return "", ""
    parts: list[str] = []
    last_ov = ""
    for key in ("inngs1", "inngs2"):
        inn = team_score.get(key)
        if not isinstance(inn, dict):
            continue
        runs = inn.get("runs")
        if runs is None:
            continue
        wkts = inn.get("wickets")
        ovs = inn.get("overs")
        w_txt = "" if (wkts is None or int(wkts) == 10) else f"/{wkts}"
        parts.append(f"{runs}{w_txt}")
        if ovs is not None and ovs != "":
            last_ov = f"{ovs} ov"
    return " & ".join(parts), last_ov


class CricbuzzProvider:
    """Fast keep-alive Cricbuzz Cricket provider with official team & series catalog."""

    name = "cricbuzz"

    def __init__(self, storage: Any = None) -> None:
        self._storage = storage
        self._local = threading.local()
        self._lock = threading.RLock()
        self._backoff_until: float = 0.0
        self._match_url_cache: dict[str, str] = {}
        self.last_logo_urls: dict[str, str] = {}
        self._catalog: list[dict[str, str]] = []
        self._catalog_ts: float = 0.0
        self._id_map: dict[str, tuple[str, str, str]] = {}  # ss_key -> (etype, cb_id, slug)
        self._wtc_teams: dict[str, str] = dict(WTC_DEFAULT_TEAMS)
        self._wtc_windows: list[list[Any]] = []
        self._wtc_ts: float = 0.0

        if storage:
            saved_cat = storage.get_kv("cricbuzz_catalog", {})
            if isinstance(saved_cat, dict) and isinstance(saved_cat.get("items"), list):
                self._catalog = saved_cat["items"]
                self._catalog_ts = float(saved_cat.get("ts") or 0.0)
            saved_map = storage.get_kv("cricbuzz_id_map", {})
            if isinstance(saved_map, dict):
                self._id_map = {
                    k: (str(v[0]), str(v[1]), str(v[2]))
                    for k, v in saved_map.items()
                    if isinstance(v, list) and len(v) == 3
                }
            saved_wtc = storage.get_kv("cricbuzz_wtc_rules", {})
            if isinstance(saved_wtc, dict):
                if isinstance(saved_wtc.get("teams"), dict) and saved_wtc["teams"]:
                    self._wtc_teams = {str(k): str(v) for k, v in saved_wtc["teams"].items()}
                if isinstance(saved_wtc.get("windows"), list):
                    self._wtc_windows = saved_wtc["windows"]
                self._wtc_ts = float(saved_wtc.get("ts") or 0.0)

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

    def _http_get_text(self, path: str, cache_bust: bool = True) -> str:
        if self.is_blocked():
            return ""
        clean_p = path.split("#", 1)[0]
        if cache_bust:
            sep = "&" if "?" in clean_p else "?"
            req_path = f"{clean_p}{sep}_={int(time.time() * 1000)}"
        else:
            req_path = clean_p
        for attempt in range(2):
            conn = self._get_conn(force_new=(attempt > 0))
            try:
                conn.request("GET", req_path, headers=_HEADERS)
                resp = conn.getresponse()
                raw = resp.read()
                if resp.status in (403, 429):
                    self._backoff_until = time.time() + 180
                    return ""
                if resp.status != 200 or not raw:
                    return ""
                if resp.getheader("Content-Encoding", "").lower() == "gzip" or raw[:2] == b"\x1f\x8b":
                    try:
                        raw = gzip.decompress(raw)
                    except Exception:
                        pass
                return raw.decode("utf-8", errors="ignore")
            except (http.client.HTTPException, OSError, TimeoutError) as exc:
                self._get_conn(force_new=True)
                if attempt == 1:
                    log.debug("Cricbuzz HTTP error on %s: %s", path, exc)
                    return ""
        return ""

    def is_blocked(self) -> bool:
        return time.time() < self._backoff_until

    @staticmethod
    def _unescape_rsc(html: str) -> str:
        return html.replace('\\"', '"')

    # ------------------------------------------------------------------
    # Official 1,000+ Team & Series Catalog
    # ------------------------------------------------------------------
    def _ensure_catalog(self, force: bool = False) -> list[dict[str, str]]:
        """Load official Cricbuzz International/League/Domestic/Women teams & active series."""
        now = time.time()
        with self._lock:
            if not force and self._catalog and (now - self._catalog_ts) < CATALOG_TTL_SEC:
                return self._catalog

        if self.is_blocked():
            return self._catalog

        team_pages = [
            ("/cricket-team", "International"),
            ("/cricket-team/league", "League"),
            ("/cricket-team/domestic", "Domestic"),
            ("/cricket-team/women", "Women"),
        ]
        items: list[dict[str, str]] = []
        seen: set[str] = set()

        def _fetch_team_dir(pair: tuple[str, str]) -> list[dict[str, str]]:
            path, fallback_cat = pair
            html = self._http_get_text(path, cache_bust=False)
            if not html:
                return []
            txt = self._unescape_rsc(html)
            tl, _ = _extract_balanced_json(txt, '"teamsList"')
            out_dir: list[dict[str, str]] = []
            if isinstance(tl, dict):
                for cat_name, rows in tl.items():
                    if not isinstance(rows, list):
                        continue
                    for t in rows:
                        if not isinstance(t, dict) or not t.get("teamId"):
                            continue
                        tid = str(t["teamId"])
                        tname = str(t.get("teamName") or "").strip()
                        sname = str(t.get("teamSName") or "").strip()
                        slug = _slugify(tname or sname)
                        img = str(t.get("imageId") or "")
                        if not tname:
                            continue
                        sub = f"{cat_name} • {sname}" if sname else f"{cat_name} • Cricbuzz Team"
                        out_dir.append({
                            "entity_type": "team",
                            "entity_id": tid,
                            "name": tname,
                            "sname": sname,
                            "slug": slug,
                            "subtitle": sub,
                            "url": f"{BASE_URL}/cricket-team/{slug}/{tid}",
                            "image_id": img,
                        })
            if not out_dir:
                for slug, tid in re.findall(r"/cricket-team/([a-z0-9-]+)/(\d+)", html):
                    out_dir.append({
                        "entity_type": "team",
                        "entity_id": tid,
                        "name": slug.replace("-", " ").title(),
                        "sname": "",
                        "slug": slug,
                        "subtitle": f"{fallback_cat} • Cricbuzz Team",
                        "url": f"{BASE_URL}/cricket-team/{slug}/{tid}",
                        "image_id": "",
                    })
            return out_dir

        def _fetch_series_dir() -> list[dict[str, str]]:
            html = self._http_get_text("/cricket-series", cache_bust=False)
            if not html:
                return []
            out_s: list[dict[str, str]] = []
            for full_p, sid, slug, raw_title in re.findall(r'href="(/cricket-series/(\d+)/([a-z0-9-]+))"[^>]*>([^<]+)<', html):
                title = html_lib.unescape(raw_title).strip()
                if not title or len(title) < 3:
                    continue
                out_s.append({
                    "entity_type": "league",
                    "entity_id": sid,
                    "name": title,
                    "sname": "",
                    "slug": slug,
                    "subtitle": "Cricket Series • Cricbuzz",
                    "url": f"{BASE_URL}{full_p}",
                    "image_id": "",
                })
            return out_s

        with ThreadPoolExecutor(max_workers=5) as pool:
            futs = [pool.submit(_fetch_team_dir, tp) for tp in team_pages]
            f_ser = pool.submit(_fetch_series_dir)
            for fut in futs:
                try:
                    for it in fut.result():
                        k = f"team:{it['entity_id']}"
                        if k not in seen:
                            seen.add(k)
                            items.append(it)
                except Exception:
                    pass
            try:
                for it in f_ser.result():
                    k = f"league:{it['entity_id']}"
                    if k not in seen:
                        seen.add(k)
                        items.append(it)
            except Exception:
                pass

        if items:
            with self._lock:
                self._catalog = items
                self._catalog_ts = now
            if self._storage:
                self._storage.set_kv("cricbuzz_catalog", {"ts": int(now), "items": items})
        return self._catalog

    def _fetch_wiki_wtc_windows(self, cycle_years: tuple[str, str] | None = None) -> list[list[Any]]:
        """Fetch official WTC series & fixture date windows from Wikipedia MediaWiki API (auto-updates per cycle)."""
        titles: list[str] = []
        if cycle_years:
            titles.append(f"{cycle_years[0]}\u2013{cycle_years[1]} World Test Championship")
        try:
            conn = http.client.HTTPSConnection("en.wikipedia.org", timeout=6)
            hdrs = {
                "User-Agent": "FootyLiveScoreApp/1.0 (https://github.com/local-app; desktop-notifier)",
                "Accept": "application/json",
                "Accept-Encoding": "gzip",
            }
            if not titles:
                conn.request("GET", "/w/api.php?action=query&list=search&srsearch=World+Test+Championship&format=json", headers=hdrs)
                r = conn.getresponse()
                raw = r.read()
                if r.getheader("Content-Encoding", "").lower() == "gzip" or raw[:2] == b"\x1f\x8b":
                    raw = gzip.decompress(raw)
                hits = json.loads(raw.decode("utf-8", "ignore")).get("query", {}).get("search", [])
                for h in hits:
                    ttl = str(h.get("title") or "")
                    if re.match(r"^\d{4}\u2013\d{4}\s+World Test Championship$", ttl):
                        titles.append(ttl)
                        break
            from urllib.parse import quote
            for ttl in titles[:2]:
                ep = f"/w/api.php?action=parse&page={quote(ttl)}&prop=wikitext&format=json"
                conn.request("GET", ep, headers=hdrs)
                r = conn.getresponse()
                raw = r.read()
                if r.getheader("Content-Encoding", "").lower() == "gzip" or raw[:2] == b"\x1f\x8b":
                    raw = gzip.decompress(raw)
                if r.status == 200 and raw:
                    data = json.loads(raw.decode("utf-8", "ignore"))
                    wt = ((data.get("parse") or {}).get("wikitext") or {}).get("*") or ""
                    wins = _parse_wiki_wtc_windows(wt)
                    if wins:
                        return wins
        except Exception as exc:
            log.debug("WTC schedule metadata lookup skipped: %s", exc)
        return []

    def _refresh_wtc_teams(self, force: bool = False) -> dict[str, str]:
        """Refresh active WTC nations & official cycle fixture windows dynamically without hardcoding."""
        now = time.time()
        with self._lock:
            if not force and self._wtc_teams and self._wtc_windows and (now - self._wtc_ts) < CATALOG_TTL_SEC:
                return dict(self._wtc_teams)

        if not self.is_blocked():
            html = self._http_get_text(WTC_SERIES_PATH, cache_bust=False)
            found: dict[str, str] = {}
            cycle_years: tuple[str, str] | None = None
            if html:
                txt = self._unescape_rsc(html)
                cyc_m = re.search(r"World Test Championship\s*\((\d{4})\s*[-–]\s*(\d{4})\)", txt)
                if cyc_m:
                    cycle_years = (cyc_m.group(1), cyc_m.group(2))
                ts_idx = txt.find("teamStandings")
                if ts_idx >= 0:
                    scope = txt[ts_idx:ts_idx + 6000]
                    for tid, tname in re.findall(r'"teamId"\s*:\s*"(\d+)"[^}]{0,160}?"teamName"\s*:\s*"([^"]+)"', scope):
                        found.setdefault(tid, _slugify(tname))
                if len(found) < 6:
                    pt_idx = txt.find("pointsTable")
                    scope = txt[pt_idx:] if pt_idx >= 0 else txt
                    for slug, tid in re.findall(r"/cricket-team/([a-z0-9-]+)/(\d+)", scope):
                        if tid in WTC_DEFAULT_TEAMS or len(found) < 12:
                            found.setdefault(tid, slug)
            teams_out = found if len(found) >= 6 else dict(self._wtc_teams)
            windows = self._fetch_wiki_wtc_windows(cycle_years)
            if teams_out or windows:
                with self._lock:
                    self._wtc_teams = teams_out
                    if windows:
                        self._wtc_windows = windows
                    self._wtc_ts = now
                if self._storage:
                    self._storage.set_kv(
                        "cricbuzz_wtc_rules",
                        {"ts": int(now), "teams": self._wtc_teams, "windows": self._wtc_windows},
                    )
        return dict(self._wtc_teams)

    def _resolve_follow_target(self, follow: dict[str, Any]) -> tuple[str, str, str] | None:
        """Resolve any Cricket follow (native cricbuzz or legacy sofascore) to (etype, cb_id, slug)."""
        etype = str(follow.get("entity_type") or "team")
        eid = str(follow.get("entity_id") or "").strip()
        fprov = str(follow.get("provider") or "cricbuzz")
        fname = str(follow.get("name") or "").strip()
        fslug = str(follow.get("slug") or "").strip()

        if etype == "match":
            return ("match", eid, fslug or "live")

        if eid == WTC_ENTITY_ID or norm_cricket_key(fname) == "iccworldtestchampionship":
            return ("league", WTC_ENTITY_ID, "icc-world-test-championship")

        # Native Cricbuzz follow IDs (numeric team/series IDs from official catalog or URL import)
        if fprov == "cricbuzz" and eid.isdigit():
            return (etype, eid, fslug or _slugify(fname))

        cache_key = f"{fprov}:{etype}:{eid or norm_cricket_key(fname)}"
        if cache_key in self._id_map:
            return self._id_map[cache_key]

        catalog = self._ensure_catalog()
        nk = norm_cricket_key(fname)
        want_type = "league" if etype == "league" else "team"
        best: dict[str, str] | None = None
        for it in catalog:
            if it["entity_type"] != want_type:
                continue
            ik = norm_cricket_key(it["name"])
            sk = norm_cricket_key(it.get("sname") or "")
            if ik == nk or sk == nk:
                best = it
                break
        if best is None and nk and len(nk) >= 4:
            for it in catalog:
                if it["entity_type"] != want_type:
                    continue
                if nk in norm_cricket_key(it["name"]):
                    best = it
                    break

        if best:
            res = (best["entity_type"], best["entity_id"], best["slug"])
            with self._lock:
                self._id_map[cache_key] = res
                if self._storage:
                    self._storage.set_kv("cricbuzz_id_map", {k: list(v) for k, v in self._id_map.items()})
            return res
        return None

    # ------------------------------------------------------------------
    # Match Parsing & Fetching
    # ------------------------------------------------------------------
    def _parse_match_blocks(self, html: str, path_hint: str = "") -> list[MatchSummary]:
        if not html:
            return []

        link_by_id: dict[str, str] = {}
        for mid, slug in re.findall(r"/live-cricket-scores/(\d+)/([a-z0-9-]+)", html):
            link_by_id.setdefault(mid, f"/live-cricket-scores/{mid}/{slug}")
        for mid, slug in re.findall(r"/cricket-scores/(\d+)/([a-z0-9-]+)", html):
            link_by_id.setdefault(mid, f"/live-cricket-scores/{mid}/{slug}")

        txt = self._unescape_rsc(html)
        out: list[MatchSummary] = []
        seen: set[str] = set()
        now = time.time()
        pos = 0
        while True:
            mi, next_pos = _extract_balanced_json(txt, '"matchInfo"', pos)
            if next_pos < 0:
                break
            pos = next_pos
            if not isinstance(mi, dict) or not mi.get("matchId"):
                continue
            mid = str(mi["matchId"])
            if mid in seen:
                continue
            seen.add(mid)

            ms: dict[str, Any] | None = None
            ms_idx = txt.find('"matchScore"', pos)
            if 0 <= ms_idx - pos <= 80:
                ms_obj, _ = _extract_balanced_json(txt, '"matchScore"', pos)
                if isinstance(ms_obj, dict):
                    ms = ms_obj

            t1 = mi.get("team1") or {}
            t2 = mi.get("team2") or {}
            t1_id = str(t1.get("teamId") or "")
            t2_id = str(t2.get("teamId") or "")
            t1_full = str(t1.get("teamName") or t1.get("teamSName") or "Team 1")
            t2_full = str(t2.get("teamName") or t2.get("teamSName") or "Team 2")
            img1 = str(t1.get("imageId") or "")
            img2 = str(t2.get("imageId") or "")
            hid = f"cb_{img1}" if img1.isdigit() else f"cbt_{t1_id}"
            aid = f"cb_{img2}" if img2.isdigit() else f"cbt_{t2_id}"
            if img1.isdigit():
                self.last_logo_urls[hid] = f"https://static.cricbuzz.com/a/img/v1/72x72/i1/c{img1}/i.jpg"
            if img2.isdigit():
                self.last_logo_urls[aid] = f"https://static.cricbuzz.com/a/img/v1/72x72/i1/c{img2}/i.jpg"

            state = str(mi.get("state") or "")
            status = str(mi.get("status") or state or "Scheduled")
            stype = _map_cb_state(state, status)

            try:
                start_ts = int(int(mi.get("startDate") or 0) / 1000)
            except (TypeError, ValueError):
                start_ts = 0
            try:
                end_ts = int(int(mi.get("endDate") or 0) / 1000)
            except (TypeError, ValueError):
                end_ts = 0

            if stype == "finished" and end_ts and end_ts < now - 12 * 3600:
                continue
            if stype == "notstarted" and start_ts and start_ts > now + 7 * 86400:
                continue

            hs, ov1 = _fmt_innings_score((ms or {}).get("team1Score"))
            aws, ov2 = _fmt_innings_score((ms or {}).get("team2Score"))
            cur_bat = str(mi.get("currBatTeamId") or "")
            if cur_bat and cur_bat == t2_id and ov2:
                min_disp = ov2
            elif cur_bat and cur_bat == t1_id and ov1:
                min_disp = ov1
            else:
                min_disp = ov2 or ov1 or state or ("LIVE" if stype == "inprogress" else "")
            if stype == "stumps":
                min_disp = "Stumps"
            elif stype == "finished" and not min_disp:
                min_disp = "FT"

            page_path = link_by_id.get(mid) or f"/live-cricket-scores/{mid}/live"
            self._match_url_cache[mid] = page_path
            sid = str(mi.get("seriesId") or "")

            out.append(
                MatchSummary(
                    provider=self.name,
                    match_id=mid,
                    sport="cricket",
                    league_id=f"cb_{sid}",
                    league_name=str(mi.get("seriesName") or "Cricket"),
                    home_id=hid,
                    home_name=t1_full,
                    away_id=aid,
                    away_name=t2_full,
                    start_ts=start_ts,
                    status_type=stype,
                    status_desc=status,
                    home_score=hs,
                    away_score=aws,
                    minute_display=min_disp,
                    url=f"{BASE_URL}{page_path}",
                    slug=page_path,
                    raw={
                        "home_tid": t1_id,
                        "away_tid": t2_id,
                        "series_id": sid,
                        "match_format": str(mi.get("matchFormat") or ""),
                        "match_desc": str(mi.get("matchDesc") or ""),
                        "end_ts": end_ts,
                    },
                )
            )
        return out

    def _is_official_wtc_match(self, match: MatchSummary) -> bool:
        raw = match.raw or {}
        if str(raw.get("match_format") or "").upper() != "TEST":
            return False
        desc_l = f"{match.league_name} {raw.get('match_desc') or ''}".lower()
        if any(k in desc_l for k in ("warm-up", "warmup", "practice", "tour match", "unofficial", "invitation", "a team")):
            return False
        if "world test championship" in desc_l or "wtc" in desc_l:
            return True
        home_tid = str(raw.get("home_tid") or "")
        away_tid = str(raw.get("away_tid") or "")
        if home_tid not in self._wtc_teams or away_tid not in self._wtc_teams:
            return False
        if self._wtc_windows:
            pair = "_".join(sorted((norm_cricket_key(match.home_name), norm_cricket_key(match.away_name))))
            ts = int(match.start_ts or 0)
            for w_pair, w_start, w_end in self._wtc_windows:
                if w_pair == pair and (ts == 0 or (w_start <= ts <= w_end)):
                    return True
            return False
        # Conservative fallback when offline before rules cache exists
        return not any(k in desc_l for k in ("one-off", "anniversary"))

    def matches_follow(self, match: MatchSummary, follow: dict[str, Any]) -> bool:
        """Match a Cricbuzz fixture strictly by resolved official team/series ID when known."""
        if follow.get("sport") != "cricket":
            return False
        etype = follow.get("entity_type")
        eid = str(follow.get("entity_id") or "")
        raw = match.raw or {}
        home_tid = str(raw.get("home_tid") or "")
        away_tid = str(raw.get("away_tid") or "")
        series_id = str(raw.get("series_id") or "")

        if etype == "match":
            return eid == match.match_id

        # Native Cricbuzz numeric ID (or legacy ID mapped via catalog) -> strict ID match!
        resolved = self._resolve_follow_target(follow)
        if resolved:
            r_type, r_id, _ = resolved
            if r_type == "team" and r_id.isdigit():
                return r_id == home_tid or r_id == away_tid
            if r_type == "league" and r_id == WTC_ENTITY_ID:
                return self._is_official_wtc_match(match)
            if r_type == "league" and r_id.isdigit():
                return r_id == series_id

        # Name fallback only for unscheduled series/teams not yet in active directory
        fname = str(follow.get("name") or "").strip()
        fk = norm_cricket_key(fname)
        if not fk:
            return False
        if etype == "league":
            lk = norm_cricket_key(match.league_name)
            return fk == lk or (len(fk) >= 5 and (fk in lk or lk in fk))
        if etype == "team":
            hk = norm_cricket_key(match.home_name)
            ak = norm_cricket_key(match.away_name)
            if fk == hk or fk == ak:
                return True
            pat = rf"\b{re.escape(fname.lower())}\b"
            return bool(re.search(pat, match.home_name.lower()) or re.search(pat, match.away_name.lower()))
        return False

    def fetch_matches_for_follows(self, follows: list[dict[str, Any]]) -> list[MatchSummary]:
        """Fetch live & upcoming Cricbuzz fixtures via per-team/series schedules + live scores."""
        cr_follows = [f for f in follows if f.get("sport") == "cricket"]
        if not cr_follows or self.is_blocked():
            return []

        paths: list[str] = ["/cricket-match/live-scores", "/cricket-match/live-scores/upcoming-matches"]
        seen_paths: set[str] = set(paths)
        for f in cr_follows:
            resolved = self._resolve_follow_target(f)
            if not resolved:
                continue
            r_type, r_id, r_slug = resolved
            if r_type == "team" and r_id.isdigit():
                p = f"/cricket-team/{r_slug}/{r_id}/schedule"
                if p not in seen_paths:
                    seen_paths.add(p)
                    paths.append(p)
            elif r_type == "league" and r_id == WTC_ENTITY_ID:
                for w_tid, w_slug in self._refresh_wtc_teams().items():
                    p = f"/cricket-team/{w_slug}/{w_tid}/schedule"
                    if p not in seen_paths:
                        seen_paths.add(p)
                        paths.append(p)
            elif r_type == "league" and r_id.isdigit():
                p = f"/cricket-series/{r_id}/{r_slug}/matches"
                if p not in seen_paths:
                    seen_paths.add(p)
                    paths.append(p)

        all_items: list[MatchSummary] = []
        with ThreadPoolExecutor(max_workers=4) as pool:
            for html in pool.map(lambda p: self._http_get_text(p, cache_bust=(p == "/cricket-match/live-scores")), paths):
                all_items.extend(self._parse_match_blocks(html))

        merged: dict[str, MatchSummary] = {}
        for m in all_items:
            if not any(self.matches_follow(m, f) for f in cr_follows):
                continue
            prev = merged.get(m.match_id)
            if prev is None:
                merged[m.match_id] = m
            elif prev.status_type != "inprogress" and m.status_type == "inprogress":
                merged[m.match_id] = m
            elif prev.status_type == "notstarted" and m.status_type == "finished":
                merged[m.match_id] = m
            elif m.home_score and not prev.home_score:
                merged[m.match_id] = m
        return list(merged.values())

    def fetch_match_details(self, match: MatchSummary) -> dict[str, Any]:
        """Fetch live scorecard/miniscore details from Cricbuzz match page."""
        page_path = match.slug or self._match_url_cache.get(match.match_id) or f"/live-cricket-scores/{match.match_id}/live"
        html = self._http_get_text(page_path, cache_bust=True)
        if not html:
            return {}
        txt = self._unescape_rsc(html)

        mi, _ = _extract_balanced_json(txt, '"matchInfo"')
        if not isinstance(mi, dict):
            mi = {}
        msd, _ = _extract_balanced_json(txt, '"matchScoreDetails"')
        if not isinstance(msd, dict):
            msd = {}
        bat_team, _ = _extract_balanced_json(txt, '"batTeam"')
        if not isinstance(bat_team, dict):
            bat_team = {}
        striker, _ = _extract_balanced_json(txt, '"batsmanStriker"')
        non_striker, _ = _extract_balanced_json(txt, '"batsmanNonStriker"')
        bowler, _ = _extract_balanced_json(txt, '"bowlerStriker"')
        toss, _ = _extract_balanced_json(txt, '"tossResults"')
        rev_target, _ = _extract_balanced_json(txt, '"revisedTarget"')

        lw_m = re.search(r'"lastWicket"\s*:\s*"([^"]*)"', txt)
        st_m = re.search(r'"batTeam"[^\}]{0,120}\}[^\}]{0,40},"status"\s*:\s*"([^"]*)"', txt)
        if not st_m:
            st_m = re.search(r'"customStatus"\s*:\s*"([^"]*)"', txt)
        rem_m = re.search(r'"remRunsToWin"\s*:\s*(\d+)', txt)
        ov_m = re.search(r'"bowlerNonStriker"\s*:\s*\{[^\}]{0,300}\}\s*,\s*"overs"\s*:\s*([0-9.]+)', txt)

        state = str(msd.get("state") or mi.get("state") or "")
        status = str((st_m.group(1) if st_m else "") or msd.get("customStatus") or mi.get("status") or match.status_desc)
        inns = msd.get("inningsScoreList") if isinstance(msd.get("inningsScoreList"), list) else []

        return {
            "provider": self.name,
            "state": state,
            "status": status,
            "stype": _map_cb_state(state, status),
            "match_format": str(msd.get("matchFormat") or mi.get("matchFormat") or ""),
            "innings": inns,
            "bat_team": bat_team,
            "striker": striker if isinstance(striker, dict) else None,
            "non_striker": non_striker if isinstance(non_striker, dict) else None,
            "bowler": bowler if isinstance(bowler, dict) else None,
            "toss": toss if isinstance(toss, dict) else {},
            "last_wicket": lw_m.group(1).strip() if lw_m else "",
            "rem_runs_to_win": int(rem_m.group(1)) if rem_m else 0,
            "revised_target": int(rev_target.get("runs") or 0) if isinstance(rev_target, dict) else 0,
            "overs": ov_m.group(1) if ov_m else "",
        }

    # ------------------------------------------------------------------
    # Search & URL Import
    # ------------------------------------------------------------------
    def search(self, query: str, sport: str = "all") -> list[SearchResult]:
        """Search all 1,000+ official Cricbuzz teams & active series with exact links."""
        if sport not in ("all", "cricket"):
            return []
        q = (query or "").strip()
        if not q:
            return []
        qk = norm_cricket_key(q)
        ql = q.lower()
        catalog = self._ensure_catalog()

        scored: list[tuple[int, SearchResult]] = []
        seen: set[str] = set()
        for it in catalog:
            name_l = it["name"].lower()
            sname_l = it.get("sname", "").lower()
            nk = norm_cricket_key(it["name"])
            if ql not in name_l and ql != sname_l and (not qk or (qk not in nk and nk not in qk)):
                continue
            key = f"{it['entity_type']}:{it['entity_id']}"
            if key in seen:
                continue
            seen.add(key)

            # Rank exact & international/women/franchise matches ahead of obscure partial hits
            is_major = any(k in it.get("subtitle", "") for k in ("Test Teams", "Women Teams", "League Teams", "Associate Teams", "T20 Franchise", "Series"))
            rank = (0 if (name_l == ql or nk == qk or sname_l == ql) else (1 if name_l.startswith(ql) else 2), 0 if is_major else 1)
            scored.append((
                rank,
                SearchResult(
                    "cricbuzz",
                    it["entity_type"],
                    it["entity_id"],
                    "cricket",
                    it["name"],
                    it["slug"],
                    it["subtitle"],
                    it["url"],
                ),
            ))

        # Include major championship / franchise leagues not listed as a single static /cricket-series ID
        for lid, lname, lslug, lsub, lurl in (
            (WTC_ENTITY_ID, "ICC World Test Championship", "icc-world-test-championship", "ICC Test Championship • All WTC Tests", WTC_SERIES_URL),
            ("cb_ipl", "Indian Premier League", "indian-premier-league", "T20 Franchise League • India", f"{BASE_URL}/cricket-series"),
            ("cb_wpl", "Women's Premier League", "womens-premier-league", "Women's T20 League • India", f"{BASE_URL}/cricket-series"),
        ):
            nk = norm_cricket_key(lname)
            if (ql in lname.lower() or (qk and qk in nk)) and f"league:{lid}" not in seen and not any(
                norm_cricket_key(x[1].name) == nk and x[1].entity_type == "league" for x in scored
            ):
                seen.add(f"league:{lid}")
                scored.append(((1, 0), SearchResult("cricbuzz", "league", lid, "cricket", lname, lslug, lsub, lurl)))

        scored.sort(key=lambda x: (x[0], len(x[1].name), x[1].name))
        return [r for _, r in scored[:15]]

    def parse_url(self, raw_url: str) -> SearchResult | None:
        """Parse pasted cricbuzz.com team, series, or match URLs cleanly."""
        url = raw_url.strip()
        if not url or "cricbuzz.com" not in url.lower():
            return None
        path = urlparse(url).path or ""

        if "world-test-championship" in path.lower():
            wtc_teams = self._refresh_wtc_teams()
            return SearchResult(
                "cricbuzz",
                "league",
                WTC_ENTITY_ID,
                "cricket",
                "ICC World Test Championship",
                "icc-world-test-championship",
                f"ICC Test Championship ({len(wtc_teams)} nations) • Cricbuzz",
                WTC_SERIES_URL,
            )

        m_team = re.search(r"/cricket-team/([a-z0-9-]+)/(\d+)", path)
        if m_team:
            slug, tid = m_team.group(1), m_team.group(2)
            cat = self._ensure_catalog()
            match_it = next((x for x in cat if x["entity_type"] == "team" and x["entity_id"] == tid), None)
            tname = match_it["name"] if match_it else slug.replace("-", " ").title()
            sub = match_it["subtitle"] if match_it else "Cricket Team • Cricbuzz"
            return SearchResult("cricbuzz", "team", tid, "cricket", tname, slug, sub, f"{BASE_URL}/cricket-team/{slug}/{tid}")

        m_ser = re.search(r"/cricket-series/(\d+)/([a-z0-9-]+)", path)
        if m_ser:
            sid, slug = m_ser.group(1), m_ser.group(2)
            cat = self._ensure_catalog()
            match_it = next((x for x in cat if x["entity_type"] == "league" and x["entity_id"] == sid), None)
            sname = match_it["name"] if match_it else slug.replace("-", " ").title()
            return SearchResult("cricbuzz", "league", sid, "cricket", sname, slug, "Cricket Series • Cricbuzz", f"{BASE_URL}/cricket-series/{sid}/{slug}")

        m_match = re.search(r"/(?:live-cricket-scores|cricket-scores)/(\d+)(?:/([a-z0-9-]+))?", path)
        if m_match:
            mid, slug = m_match.group(1), m_match.group(2) or "live"
            full_path = f"/live-cricket-scores/{mid}/{slug}"
            dummy = MatchSummary("cricbuzz", mid, "cricket", "", "Cricket", "", "Team 1", "", "Team 2", 0, "inprogress", "", "", "", "", url, full_path)
            det = self.fetch_match_details(dummy)
            title = det.get("status") or slug.replace("-", " ").title()
            return SearchResult("cricbuzz", "match", mid, "cricket", f"Cricbuzz Match {mid}", full_path, str(title)[:60], f"{BASE_URL}{full_path}")

        return None
