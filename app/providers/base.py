"""Normalized data models and provider interface for Football, Cricket, F1 & other sports."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any


@dataclass(slots=True)
class SearchResult:
    provider: str           # "sofascore" | "fotmob"
    entity_type: str        # "team" | "league" | "match"
    entity_id: str
    sport: str              # "football" | "cricket" | "motorsport" | ...
    name: str
    slug: str = ""
    subtitle: str = ""
    url: str = ""


@dataclass(slots=True)
class MatchSummary:
    provider: str
    match_id: str
    sport: str              # "football" | "cricket" | "motorsport" | ...
    league_id: str
    league_name: str
    home_id: str
    home_name: str
    away_id: str
    away_name: str
    start_ts: int           # Unix epoch seconds (0 if unknown)
    status_type: str        # "notstarted" | "inprogress" | "finished" | "interrupted" | "postponed"
    status_desc: str        # e.g. "HT", "62'", "Stumps", "Rain Delay", "FT", "Race"
    home_score: str = ""    # String to support cricket e.g. "142/4 (16.3)" or football "2"
    away_score: str = ""
    minute_display: str = ""
    url: str = ""
    slug: str = ""
    raw: dict[str, Any] = field(default_factory=dict, repr=False)

    @property
    def display_scoreline(self) -> str:
        if self.home_score != "" or self.away_score != "":
            hs = self.home_score if self.home_score != "" else "0"
            aws = self.away_score if self.away_score != "" else "0"
            return f"{self.home_name} {hs} - {aws} {self.away_name}"
        return f"{self.home_name} vs {self.away_name}"


@dataclass(slots=True)
class MatchEvent:
    """Normalized notification-ready event produced by state diffing."""

    dedupe_key: str         # Stable key for SQLite seen_events
    provider: str
    match_id: str
    sport: str
    toggle_key: str         # Exact key in config.DEFAULT_NOTIFY_PREFS
    title: str
    body: str
    attribution: str = ""
    launch_url: str = ""
    is_urgent: bool = False
    toast_tag: str = ""     # Windows Action Center Tag for in-place updates
    toast_group: str = ""   # Windows Action Center Group for in-place updates
    silent_update: bool = False  # True when updating an already-shown toast in-place


class BaseProvider(ABC):
    """Abstract base class for live-score providers."""

    name: str = ""

    @abstractmethod
    def search(self, query: str, sport: str = "all") -> list[SearchResult]:
        """Search teams, leagues, and matches."""

    @abstractmethod
    def fetch_daily_schedule(self, date_str: str, sports: set[str]) -> list[MatchSummary]:
        """Fetch scheduled/live/finished matches for YYYY-MM-DD across requested sports."""

    @abstractmethod
    def fetch_live_matches(self, sports: set[str]) -> list[MatchSummary]:
        """Fetch currently live matches across requested sports."""

    @abstractmethod
    def fetch_match_details(self, match: MatchSummary) -> dict[str, Any]:
        """Fetch full match details/incidents/lineups/scorecard for diffing."""
