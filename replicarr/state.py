from __future__ import annotations

import json
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence


@dataclass(frozen=True)
class CachedAvailability:
    """Entrée de cache TMDB watch/providers pour un titre et une région."""

    media_type: str
    tmdb_id: str
    region: str
    flatrate: tuple[dict[str, object], ...]
    link: str | None
    fetched_at: float
    status_code: int
    offers: dict[str, tuple[dict[str, object], ...]] = field(default_factory=dict)

    def _ids_from_entries(self, entries: Sequence[dict[str, object]]) -> frozenset[int]:
        ids: set[int] = set()
        for entry in entries:
            pid = entry.get("provider_id")
            if isinstance(pid, int) and not isinstance(pid, bool):
                ids.add(pid)
        return frozenset(ids)

    @property
    def provider_ids(self) -> frozenset[int]:
        return self.provider_ids_for(("flatrate",))

    def provider_ids_for(self, offer_types: Sequence[str]) -> frozenset[int]:
        ids: set[int] = set()
        source = self.offers if self.offers else {"flatrate": self.flatrate}
        for offer in offer_types:
            entries = source.get(offer.lower(), ())
            ids.update(self._ids_from_entries(entries))
        return frozenset(ids)


class StateStore:
    """Stockage SQLite local (thread-safe) : cache TMDB, propriété des tags, historique et doublons."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS applied_tags (
                    item_id TEXT NOT NULL,
                    tag TEXT NOT NULL,
                    provider_id INTEGER,
                    applied_at TEXT NOT NULL,
                    PRIMARY KEY (item_id, tag)
                )
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS tmdb_cache (
                    media_type TEXT NOT NULL,
                    tmdb_id TEXT NOT NULL,
                    region TEXT NOT NULL,
                    flatrate_json TEXT NOT NULL,
                    offers_json TEXT,
                    link TEXT,
                    fetched_at REAL NOT NULL,
                    status_code INTEGER NOT NULL,
                    PRIMARY KEY (media_type, tmdb_id, region)
                )
                """
            )
            cols = {
                str(r["name"])
                for r in self._conn.execute("PRAGMA table_info(tmdb_cache)").fetchall()
            }
            if "offers_json" not in cols:
                self._conn.execute("ALTER TABLE tmdb_cache ADD COLUMN offers_json TEXT")

            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS runs_history (
                    run_id TEXT PRIMARY KEY,
                    started_at TEXT NOT NULL,
                    trigger TEXT NOT NULL,
                    dry_run INTEGER NOT NULL,
                    region TEXT NOT NULL,
                    summary_json TEXT NOT NULL
                )
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS snapshots (
                    name TEXT PRIMARY KEY,
                    updated_at TEXT NOT NULL,
                    payload_json TEXT NOT NULL
                )
                """
            )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> StateStore:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    # --- Propriété des tags posés par le script ---

    def get_owned_tags(self, item_id: str) -> set[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT tag FROM applied_tags WHERE item_id = ?",
                (item_id,),
            ).fetchall()
        return {str(row["tag"]) for row in rows}

    def record_applied_tag(
        self,
        item_id: str,
        tag: str,
        provider_id: int | None = None,
        applied_at: str | None = None,
    ) -> None:
        ts = applied_at or datetime.now(timezone.utc).isoformat()
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO applied_tags (item_id, tag, provider_id, applied_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(item_id, tag) DO UPDATE SET
                    provider_id = excluded.provider_id,
                    applied_at = excluded.applied_at
                """,
                (item_id, tag, provider_id, ts),
            )

    def remove_applied_tag(self, item_id: str, tag: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "DELETE FROM applied_tags WHERE item_id = ? AND tag = ?",
                (item_id, tag),
            )

    # --- Cache TMDB ---

    def get_cached_availability(
        self,
        media_type: str,
        tmdb_id: str,
        region: str,
        ttl_seconds: int,
        not_found_ttl_seconds: int,
        now: float | None = None,
    ) -> CachedAvailability | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT media_type, tmdb_id, region, flatrate_json, offers_json, link, fetched_at, status_code
                FROM tmdb_cache
                WHERE media_type = ? AND tmdb_id = ? AND region = ?
                """,
                (media_type, str(tmdb_id), region.upper()),
            ).fetchone()
        if row is None:
            return None

        current_time = time.time() if now is None else now
        fetched_at = float(row["fetched_at"])
        status_code = int(row["status_code"])
        effective_ttl = not_found_ttl_seconds if status_code == 404 else ttl_seconds
        if current_time - fetched_at > effective_ttl:
            return None

        parsed_flatrate = json.loads(str(row["flatrate_json"]))
        flatrate_tuple = tuple(parsed_flatrate if isinstance(parsed_flatrate, list) else [])

        offers_map: dict[str, tuple[dict[str, object], ...]] = {}
        raw_offers = row["offers_json"]
        if raw_offers:
            parsed_offers = json.loads(str(raw_offers))
            if isinstance(parsed_offers, dict):
                for offer_key, entries in parsed_offers.items():
                    if isinstance(entries, list):
                        offers_map[str(offer_key).lower()] = tuple(entries)
        if not offers_map:
            offers_map["flatrate"] = flatrate_tuple

        return CachedAvailability(
            media_type=str(row["media_type"]),
            tmdb_id=str(row["tmdb_id"]),
            region=str(row["region"]),
            flatrate=flatrate_tuple,
            link=None if row["link"] is None else str(row["link"]),
            fetched_at=fetched_at,
            status_code=status_code,
            offers=offers_map,
        )

    def save_cached_availability(
        self,
        media_type: str,
        tmdb_id: str,
        region: str,
        flatrate: list[dict[str, object]],
        link: str | None,
        status_code: int = 200,
        fetched_at: float | None = None,
        offers: dict[str, list[dict[str, object]]] | None = None,
    ) -> CachedAvailability:
        ts = time.time() if fetched_at is None else fetched_at
        region_up = region.upper()
        offers_dict = offers if offers is not None else {"flatrate": flatrate}
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO tmdb_cache (media_type, tmdb_id, region, flatrate_json, offers_json, link, fetched_at, status_code)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(media_type, tmdb_id, region) DO UPDATE SET
                    flatrate_json = excluded.flatrate_json,
                    offers_json = excluded.offers_json,
                    link = excluded.link,
                    fetched_at = excluded.fetched_at,
                    status_code = excluded.status_code
                """,
                (
                    media_type,
                    str(tmdb_id),
                    region_up,
                    json.dumps(flatrate, ensure_ascii=False),
                    json.dumps(offers_dict, ensure_ascii=False),
                    link,
                    ts,
                    status_code,
                ),
            )
        return CachedAvailability(
            media_type=media_type,
            tmdb_id=str(tmdb_id),
            region=region_up,
            flatrate=tuple(flatrate),
            link=link,
            fetched_at=ts,
            status_code=status_code,
            offers={k: tuple(v) for k, v in offers_dict.items()},
        )

    # --- Historique des exécutions & instantanés (doublons) ---

    def record_run(
        self,
        run_id: str,
        *,
        trigger: str,
        dry_run: bool,
        region: str,
        summary: dict[str, Any],
        started_at: str | None = None,
    ) -> None:
        ts = started_at or datetime.now(timezone.utc).isoformat()
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO runs_history (run_id, started_at, trigger, dry_run, region, summary_json)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (run_id, ts, trigger, 1 if dry_run else 0, region, json.dumps(summary, ensure_ascii=False)),
            )

    def get_recent_runs(self, limit: int = 25) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT run_id, started_at, trigger, dry_run, region, summary_json
                FROM runs_history
                ORDER BY started_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            out.append(
                {
                    "run_id": str(r["run_id"]),
                    "started_at": str(r["started_at"]),
                    "trigger": str(r["trigger"]),
                    "dry_run": bool(r["dry_run"]),
                    "region": str(r["region"]),
                    "summary": json.loads(str(r["summary_json"])),
                }
            )
        return out

    def save_snapshot(self, name: str, payload: dict[str, Any]) -> None:
        ts = datetime.now(timezone.utc).isoformat()
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO snapshots (name, updated_at, payload_json)
                VALUES (?, ?, ?)
                """,
                (name, ts, json.dumps(payload, ensure_ascii=False)),
            )

    def get_snapshot(self, name: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT updated_at, payload_json FROM snapshots WHERE name = ?",
                (name,),
            ).fetchone()
        if row is None:
            return None
        return {
            "updated_at": str(row["updated_at"]),
            "payload": json.loads(str(row["payload_json"])),
        }

    def get_stats(self) -> dict[str, object]:
        with self._lock:
            tag_rows = self._conn.execute(
                "SELECT tag, COUNT(*) AS cnt FROM applied_tags GROUP BY tag ORDER BY tag"
            ).fetchall()
            total_tags = self._conn.execute("SELECT COUNT(*) FROM applied_tags").fetchone()[0]
            total_items = self._conn.execute("SELECT COUNT(DISTINCT item_id) FROM applied_tags").fetchone()[0]
            cache_count = self._conn.execute("SELECT COUNT(*) FROM tmdb_cache").fetchone()[0]
            runs_count = self._conn.execute("SELECT COUNT(*) FROM runs_history").fetchone()[0]
        return {
            "tracked_tags_total": int(total_tags),
            "tracked_items_total": int(total_items),
            "tracked_tags_by_name": {str(r["tag"]): int(r["cnt"]) for r in tag_rows},
            "tmdb_cache_entries": int(cache_count),
            "runs_history_count": int(runs_count),
        }
