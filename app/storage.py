"""SQLite persistence layer for settings, follows, per-follow overrides, and event deduplication."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from app.config import DB_PATH, DEFAULT_NOTIFY_PREFS, DEFAULT_SETTINGS, ensure_dirs, sanitize_settings


class Storage:
    """Thread-safe tiny SQLite store for app state and event deduplication."""

    def __init__(self, db_path: Path = DB_PATH) -> None:
        ensure_dirs()
        self.db_path = db_path
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL;")
            cur.execute("PRAGMA synchronous=NORMAL;")
            cur.executescript(
                """
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS follows (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    provider TEXT NOT NULL,
                    entity_type TEXT NOT NULL,
                    entity_id TEXT NOT NULL,
                    sport TEXT NOT NULL DEFAULT 'football',
                    name TEXT NOT NULL,
                    slug TEXT NOT NULL DEFAULT '',
                    subtitle TEXT NOT NULL DEFAULT '',
                    overrides_json TEXT NOT NULL DEFAULT '{}',
                    source_provider TEXT NOT NULL DEFAULT 'auto',
                    enabled INTEGER NOT NULL DEFAULT 1,
                    created_at INTEGER NOT NULL,
                    UNIQUE(provider, entity_type, entity_id)
                );
                CREATE TABLE IF NOT EXISTS seen_events (
                    dedupe_key TEXT PRIMARY KEY,
                    provider TEXT NOT NULL,
                    match_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    created_at INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_seen_created ON seen_events(created_at);
                CREATE TABLE IF NOT EXISTS match_snapshots (
                    snapshot_key TEXT PRIMARY KEY,
                    provider TEXT NOT NULL,
                    match_id TEXT NOT NULL,
                    sport TEXT NOT NULL,
                    state_json TEXT NOT NULL,
                    updated_at INTEGER NOT NULL
                );
                """
            )
            cols = {r["name"] for r in cur.execute("PRAGMA table_info(follows)").fetchall()}
            if "source_provider" not in cols:
                cur.execute("ALTER TABLE follows ADD COLUMN source_provider TEXT NOT NULL DEFAULT 'auto'")
            self._conn.commit()
            self.prune_old_records()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ------------------------------------------------------------------
    # Settings
    # ------------------------------------------------------------------
    def get_settings(self) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM settings WHERE key = 'app_settings'"
            ).fetchone()
        if not row:
            return sanitize_settings(DEFAULT_SETTINGS)
        try:
            data = json.loads(row["value"])
        except json.JSONDecodeError:
            data = {}
        return sanitize_settings(data)

    def save_settings(self, new_settings: dict[str, Any]) -> dict[str, Any]:
        cleaned = sanitize_settings(new_settings)
        payload = json.dumps(cleaned, separators=(",", ":"))
        with self._lock:
            self._conn.execute(
                "INSERT INTO settings(key, value) VALUES('app_settings', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (payload,),
            )
            self._conn.commit()
        return cleaned

    def update_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        current = self.get_settings()
        if "notify_prefs" in patch and isinstance(patch["notify_prefs"], dict):
            merged_prefs = dict(current["notify_prefs"])
            merged_prefs.update(patch["notify_prefs"])
            patch = {**patch, "notify_prefs": merged_prefs}
        if "event_sounds" in patch and isinstance(patch["event_sounds"], dict):
            merged_sounds = dict(current["event_sounds"])
            merged_sounds.update(patch["event_sounds"])
            patch = {**patch, "event_sounds": merged_sounds}
        current.update(patch)
        return self.save_settings(current)

    # ------------------------------------------------------------------
    # Follows & Per-Follow Overrides
    # ------------------------------------------------------------------
    @staticmethod
    def _row_to_follow(row: sqlite3.Row) -> dict[str, Any]:
        try:
            overrides = json.loads(row["overrides_json"] or "{}")
            if not isinstance(overrides, dict):
                overrides = {}
        except json.JSONDecodeError:
            overrides = {}
        return {
            "id": row["id"],
            "provider": row["provider"],
            "entity_type": row["entity_type"],
            "entity_id": row["entity_id"],
            "sport": row["sport"],
            "name": row["name"],
            "slug": row["slug"],
            "subtitle": row["subtitle"],
            "overrides": overrides,
            "source_provider": str(row["source_provider"] or "auto") if "source_provider" in row.keys() else "auto",
            "enabled": bool(row["enabled"]),
            "created_at": row["created_at"],
        }

    def list_follows(self, enabled_only: bool = False) -> list[dict[str, Any]]:
        query = "SELECT * FROM follows"
        if enabled_only:
            query += " WHERE enabled = 1"
        query += " ORDER BY entity_type ASC, name COLLATE NOCASE ASC"
        with self._lock:
            rows = self._conn.execute(query).fetchall()
        return [self._row_to_follow(r) for r in rows]

    @staticmethod
    def _clean_source_provider(val: str | None, sport: str = "football") -> str:
        s = str(val or "auto").strip().lower()
        if s in ("auto", "sofascore", "fotmob", "cricbuzz"):
            return s
        return "sofascore" if sport == "motorsport" else "auto"

    def add_follow(
        self,
        provider: str,
        entity_type: str,
        entity_id: str,
        name: str,
        sport: str = "football",
        slug: str = "",
        subtitle: str = "",
        overrides: dict[str, bool] | None = None,
        source_provider: str | None = None,
    ) -> dict[str, Any]:
        clean_overrides = self._clean_overrides(overrides or {})
        if source_provider is None:
            sp_pin = "sofascore" if sport == "motorsport" else "auto"
        else:
            sp_pin = self._clean_source_provider(source_provider, sport)
        now = int(time.time())
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO follows(provider, entity_type, entity_id, sport, name, slug, subtitle, overrides_json, source_provider, enabled, created_at)
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
                ON CONFLICT(provider, entity_type, entity_id) DO UPDATE SET
                    sport = excluded.sport,
                    name = excluded.name,
                    slug = COALESCE(NULLIF(excluded.slug, ''), follows.slug),
                    subtitle = COALESCE(NULLIF(excluded.subtitle, ''), follows.subtitle),
                    enabled = 1
                """,
                (
                    provider,
                    entity_type,
                    str(entity_id),
                    sport,
                    name,
                    slug,
                    subtitle,
                    json.dumps(clean_overrides, separators=(",", ":")),
                    sp_pin,
                    now,
                ),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM follows WHERE provider = ? AND entity_type = ? AND entity_id = ?",
                (provider, entity_type, str(entity_id)),
            ).fetchone()
        return self._row_to_follow(row)

    def update_follow(
        self,
        follow_id: int,
        enabled: bool | None = None,
        overrides: dict[str, bool | None] | None = None,
        source_provider: str | None = None,
    ) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM follows WHERE id = ?", (follow_id,)).fetchone()
            if not row:
                return None
            new_enabled = row["enabled"] if enabled is None else (1 if enabled else 0)
            if overrides is not None:
                clean_overrides = self._clean_overrides(overrides)
                overrides_json = json.dumps(clean_overrides, separators=(",", ":"))
            else:
                overrides_json = row["overrides_json"]
            cur_sp = str(row["source_provider"] or "auto") if "source_provider" in row.keys() else "auto"
            new_sp = cur_sp if source_provider is None else self._clean_source_provider(source_provider, str(row["sport"] or "football"))
            self._conn.execute(
                "UPDATE follows SET enabled = ?, overrides_json = ?, source_provider = ? WHERE id = ?",
                (new_enabled, overrides_json, new_sp, follow_id),
            )
            self._conn.commit()
            updated = self._conn.execute("SELECT * FROM follows WHERE id = ?", (follow_id,)).fetchone()
        return self._row_to_follow(updated)

    def remove_follow(self, follow_id: int) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM follows WHERE id = ?", (follow_id,))
            self._conn.commit()
            return cur.rowcount > 0

    @staticmethod
    def _clean_overrides(raw: dict[str, Any]) -> dict[str, bool]:
        cleaned: dict[str, bool] = {}
        for k, v in raw.items():
            if k in DEFAULT_NOTIFY_PREFS and v is not None:
                cleaned[k] = bool(v)
        return cleaned

    # ------------------------------------------------------------------
    # Deduplication & Snapshots
    # ------------------------------------------------------------------
    def mark_event_seen(self, dedupe_key: str, provider: str, match_id: str, event_type: str) -> bool:
        """Atomically record event key. Returns True if newly inserted, False if duplicate."""
        now = int(time.time())
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT OR IGNORE INTO seen_events(dedupe_key, provider, match_id, event_type, created_at)
                VALUES(?, ?, ?, ?, ?)
                """,
                (dedupe_key, provider, str(match_id), event_type, now),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def is_event_seen(self, dedupe_key: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM seen_events WHERE dedupe_key = ?", (dedupe_key,)
            ).fetchone()
        return row is not None

    def get_snapshot(self, provider: str, match_id: str) -> dict[str, Any] | None:
        key = f"{provider}:{match_id}"
        with self._lock:
            row = self._conn.execute(
                "SELECT state_json FROM match_snapshots WHERE snapshot_key = ?", (key,)
            ).fetchone()
        if not row:
            return None
        try:
            return json.loads(row["state_json"])
        except json.JSONDecodeError:
            return None

    def save_snapshot(self, provider: str, match_id: str, sport: str, state: dict[str, Any]) -> None:
        key = f"{provider}:{match_id}"
        now = int(time.time())
        payload = json.dumps(state, separators=(",", ":"))
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO match_snapshots(snapshot_key, provider, match_id, sport, state_json, updated_at)
                VALUES(?, ?, ?, ?, ?, ?)
                ON CONFLICT(snapshot_key) DO UPDATE SET
                    state_json = excluded.state_json,
                    updated_at = excluded.updated_at
                """,
                (key, provider, str(match_id), sport, payload, now),
            )
            self._conn.commit()

    def prune_old_records(self, max_age_seconds: int = 7 * 86400) -> None:
        cutoff = int(time.time()) - max_age_seconds
        with self._lock:
            self._conn.execute("DELETE FROM seen_events WHERE created_at < ?", (cutoff,))
            self._conn.execute("DELETE FROM match_snapshots WHERE updated_at < ?", (cutoff,))
            self._conn.commit()

    def get_kv(self, key: str, default: Any = None) -> Any:
        with self._lock:
            row = self._conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        if not row:
            return default
        try:
            return json.loads(row["value"])
        except json.JSONDecodeError:
            return default

    def set_kv(self, key: str, value: Any) -> None:
        payload = json.dumps(value, separators=(",", ":"))
        with self._lock:
            self._conn.execute(
                "INSERT INTO settings(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, payload),
            )
            self._conn.commit()
