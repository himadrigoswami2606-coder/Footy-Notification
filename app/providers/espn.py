"""Public ESPN scoreboard JSON provider (fast, un-gated football live & schedule feed)."""

from __future__ import annotations

from datetime import datetime, timezone
import logging
import re
import threading
import unicodedata
from typing import Any

from curl_cffi import requests
from curl_cffi.const import CurlOpt

from app.providers.base import MatchSummary

log = logging.getLogger(__name__)

ESPN_SOCCER_BASE = "https://site.api.espn.com/apis/site/v2/sports/soccer"

SOFASCORE_LEAGUE_TO_ESPN: dict[str, tuple[str, str]] = {
    "7": ("uefa.champions", "UEFA Champions League"),
    "679": ("uefa.europa", "UEFA Europa League"),
    "17015": ("uefa.europa.conf", "UEFA Conference League"),
    "10783": ("uefa.nations", "UEFA Nations League"),
    "1900": ("ind.1", "Indian Super League"),
    "668": ("afc.cup", "AFC Champions League Two"),
    "17": ("eng.1", "Premier League"),
    "8": ("esp.1", "LaLiga"),
    "23": ("ita.1", "Serie A"),
    "35": ("ger.1", "Bundesliga"),
    "34": ("fra.1", "Ligue 1"),
}

_ALIASES = {
    "internazionale": "inter",
    "manchesterunited": "manunited",
    "manutd": "manunited",
    "manchestercity": "mancity",
    "parissaintgermain": "psg",
    "wolverhamptonwanderers": "wolves",
    "tottenhamhotspur": "tottenham",
    "atleticomadrid": "atletico",
    "borussiadortmund": "dortmund",
    "lasklinz": "lask",
    "bodoglimt": "bodoglimt",
    "bayernmunich": "bayern",
    "bayernmunchen": "bayern",
}


_LATIN_TRANS = str.maketrans({
    "ø": "o", "Ø": "O",
    "æ": "ae", "Æ": "AE",
    "œ": "oe", "Œ": "OE",
    "ß": "ss",
    "ł": "l", "Ł": "L",
    "đ": "d", "Đ": "D",
    "ð": "d", "Ð": "D",
    "þ": "th", "Þ": "TH",
})


def transliterate_latin(name: str) -> str:
    """Transliterate Nordic/European characters (e.g. ø->o, ß->ss) + strip accents."""
    s = (name or "").translate(_LATIN_TRANS)
    return unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode("ascii").lower()


def norm_team_key(name: str) -> str:
    """Normalize team name across Sofascore, ESPN, and FotMob while preserving Women/Reserves/U23 distinctions."""
    s = transliterate_latin(name)
    for strip_tok in ("fc", "cf", "sc", "afc", "sk", "rc", "sv", "fk", "bk", "club", "super giant"):
        s = re.sub(rf"\b{re.escape(strip_tok)}\b", " ", s)
    clean = re.sub(r"[^a-z0-9]", "", s)
    return _ALIASES.get(clean, clean)


def follow_effective_name(follow: dict[str, Any]) -> str:
    """Include squad qualifiers from subtitle (e.g. 'Women') so Men/Women teams never collide."""
    name = str(follow.get("name") or "").strip()
    sub = str(follow.get("subtitle") or "").lower()
    if ("women" in sub or "female" in sub) and "women" not in name.lower():
        return f"{name} Women"
    return name


def _parse_espn_ts(iso_str: str | None) -> int:
    if not iso_str:
        return 0
    try:
        dt = datetime.fromisoformat(str(iso_str).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except ValueError:
        return 0


class ESPNFallbackProvider:
    """Fetches live & scheduled football fixtures from ESPN's open scoreboard JSON."""

    name = "espn"

    def __init__(self) -> None:
        self._local = threading.local()
        self._event_league: dict[str, str] = {}
        self.last_logo_urls: dict[str, str] = {}

    def _session(self) -> requests.Session:
        sess = getattr(self._local, "session", None)
        if sess is None:
            sess = requests.Session(
                impersonate="chrome",
                curl_options={CurlOpt.IPRESOLVE: 1, CurlOpt.HTTP_VERSION: 4},
            )
            self._local.session = sess
        return sess

    def _get(self, url: str) -> dict[str, Any] | None:
        try:
            r = self._session().get(url, timeout=12)
            if r.status_code == 200:
                return r.json()
        except Exception as exc:
            log.debug("ESPN request failed on %s: %s", url, exc)
        return None

    def _parse_event(self, ev: dict[str, Any], league_slug: str, league_name: str, league_id: str) -> MatchSummary | None:
        comps = ev.get("competitions") or []
        if not comps:
            return None
        comp = comps[0]
        competitors = comp.get("competitors") or []
        if len(competitors) < 2:
            return None

        home = next((c for c in competitors if c.get("homeAway") == "home"), competitors[0])
        away = next((c for c in competitors if c.get("homeAway") == "away"), competitors[1])
        hteam = home.get("team") or {}
        ateam = away.get("team") or {}

        hid = f"espn_{hteam.get('id') or ''}"
        aid = f"espn_{ateam.get('id') or ''}"
        if hteam.get("logo"):
            self.last_logo_urls[hid] = str(hteam["logo"])
        if ateam.get("logo"):
            self.last_logo_urls[aid] = str(ateam["logo"])

        st_obj = comp.get("status") or {}
        st_type = st_obj.get("type") or {}
        state = str(st_type.get("state") or "pre").lower()
        st_name = str(st_type.get("name") or "")
        clock = str(st_obj.get("displayClock") or "")

        if state == "in":
            status_type = "inprogress"
            status_desc = "HT" if "HALFTIME" in st_name else (clock or st_type.get("shortDetail") or "LIVE")
        elif state == "post":
            status_type = "finished"
            status_desc = str(st_type.get("shortDetail") or "FT")
        else:
            status_type = "notstarted"
            status_desc = "Not started"

        hs = str(home.get("score") or "0") if status_type != "notstarted" else ""
        aws = str(away.get("score") or "0") if status_type != "notstarted" else ""

        mid = str(ev.get("id"))
        self._event_league[mid] = league_slug
        links = ev.get("links") or []
        url = str(links[0].get("href")) if links else f"https://www.espn.com/soccer/match/_/gameId/{mid}"

        return MatchSummary(
            provider=self.name,
            match_id=mid,
            sport="football",
            league_id=league_id,
            league_name=league_name,
            home_id=hid,
            home_name=str(hteam.get("displayName") or hteam.get("name") or "Home"),
            away_id=aid,
            away_name=str(ateam.get("displayName") or ateam.get("name") or "Away"),
            start_ts=_parse_espn_ts(ev.get("date")),
            status_type=status_type,
            status_desc=status_desc,
            home_score=hs,
            away_score=aws,
            minute_display=status_desc,
            url=url,
            slug=league_slug,
            raw={"details": comp.get("details") or []},
        )

    def fetch_matches_for_follows(self, follows: list[dict[str, Any]]) -> list[MatchSummary]:
        followed_leagues: dict[str, tuple[str, str]] = {}
        team_tokens: list[str] = []

        for f in follows:
            if f.get("sport") != "football":
                continue
            etype = f.get("entity_type")
            eid = str(f.get("entity_id") or "")
            name = str(f.get("name") or "")
            if etype == "league" and eid in SOFASCORE_LEAGUE_TO_ESPN:
                slug, lname = SOFASCORE_LEAGUE_TO_ESPN[eid]
                followed_leagues[slug] = (eid, lname)
            elif etype == "team":
                tok = norm_team_key(name)
                if tok and not any(k in name.lower() for k in ("women", "reserve", "u17", "u23", "u19")):
                    team_tokens.append(tok)

        targets: list[tuple[str, str, str]] = [
            (slug, eid, lname) for slug, (eid, lname) in followed_leagues.items()
        ]
        targets.append(("all", "", "Football"))

        seen_ids: set[str] = set()
        out: list[MatchSummary] = []

        for slug, lid, lname in targets:
            data = self._get(f"{ESPN_SOCCER_BASE}/{slug}/scoreboard")
            if not data:
                continue
            lg_meta = (data.get("leagues") or [{}])[0]
            resolved_lname = lname if slug != "all" else str(lg_meta.get("name") or "Football")
            for ev in data.get("events", []):
                mid = str(ev.get("id") or "")
                if not mid or mid in seen_ids:
                    continue
                ev_lname = str(((ev.get("competitions") or [{}])[0].get("league") or {}).get("name") or resolved_lname) if slug == "all" else resolved_lname
                m = self._parse_event(ev, slug, ev_lname, lid)
                if not m:
                    continue
                if slug != "all":
                    seen_ids.add(mid)
                    out.append(m)
                else:
                    hn = norm_team_key(m.home_name)
                    an = norm_team_key(m.away_name)
                    if any(tok == hn or tok == an or (len(tok) >= 5 and (tok in hn or tok in an)) for tok in team_tokens):
                        seen_ids.add(mid)
                        out.append(m)

        return out

    def fetch_match_details(self, match: MatchSummary) -> dict[str, Any]:
        slug = match.slug or self._event_league.get(match.match_id) or "all"
        if slug == "all":
            return match.raw if isinstance(match.raw, dict) else {}
        data = self._get(f"{ESPN_SOCCER_BASE}/{slug}/summary?event={match.match_id}")
        if data:
            return data
        return match.raw if isinstance(match.raw, dict) else {}
