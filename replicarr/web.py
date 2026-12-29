from __future__ import annotations

import base64
import hmac
import json
import logging
import threading
import urllib.parse
from collections import deque
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from replicarr import APP_NAME, JUSTWATCH_ATTRIBUTION, __version__
from replicarr.arr import ArrError, RadarrClient, SonarrClient
from replicarr.config import (
    DEFAULT_WEB_HOST,
    DEFAULT_WEB_PORT,
    apply_config_overrides,
    load_platforms_config,
    load_platforms_config_from_dict,
    load_settings,
    normalize_base_path,
    save_platforms_config,
    save_settings_json,
)
from replicarr.duplicates import build_duplicates_report, export_duplicates_csv, format_bytes
from replicarr.jellyfin import JellyfinClient, JellyfinError
from replicarr.notifications import (
    NotificationError,
    dispatch_notification,
    format_sync_notification,
    send_to_channel,
)
from replicarr.scheduler import CronExpression, CronScheduler
from replicarr.state import StateStore
from replicarr.tagger import run_sync
from replicarr.tmdb import TmdbClient, TmdbError, verify_configured_providers

logger = logging.getLogger(__name__)

_UI_DIR = Path(__file__).resolve().parent / "ui"
_MAX_SECRET_PLACEHOLDER_PREFIX = "••••"


def _is_masked_or_empty(val: Any) -> bool:
    if val is None:
        return True
    s = str(val).strip()
    return not s or s.startswith(_MAX_SECRET_PLACEHOLDER_PREFIX)


def _normalize_service_url(raw: Any, label: str) -> str:
    val = str(raw or "").strip().rstrip("/")
    if not val:
        return ""
    if not val.startswith(("http://", "https://")):
        raise ValueError(f"URL {label} invalide : doit commencer par http:// ou https:// (reçu: {val!r})")
    return val


def _merge_secret(existing: str, submitted: Any, clear: bool = False) -> str:
    if clear:
        return ""
    if _is_masked_or_empty(submitted):
        return existing
    return str(submitted).strip()


def _load_raw_settings_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _tail_log_file(path: Path, lines: int = 120) -> list[str]:
    if not path.is_file():
        return []
    buf: deque[str] = deque(maxlen=max(1, min(lines, 500)))
    with path.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            buf.append(line.rstrip("\n"))
    return list(buf)


def _summarize_duplicates_snapshot(dup_snap: dict[str, Any] | None) -> dict[str, Any] | None:
    if not dup_snap:
        return None
    payload = dup_snap.get("payload") or {}
    dups = payload.get("duplicates") or []
    movies_count = 0
    series_count = 0
    radarr_size = 0
    sonarr_size = 0
    by_platform: dict[str, dict[str, Any]] = {}
    for d in dups:
        mtype = d.get("media_type")
        size = int(d.get("size_on_disk") or 0)
        src = d.get("source")
        if mtype == "movie" or src == "radarr":
            movies_count += 1
            radarr_size += size
        elif mtype == "tv" or src == "sonarr":
            series_count += 1
            sonarr_size += size
        for plat in d.get("platforms") or []:
            bucket = by_platform.setdefault(
                plat, {"count": 0, "movies_count": 0, "series_count": 0, "size_bytes": 0}
            )
            bucket["count"] += 1
            if mtype == "movie" or src == "radarr":
                bucket["movies_count"] += 1
            elif mtype == "tv" or src == "sonarr":
                bucket["series_count"] += 1
            bucket["size_bytes"] += size
    for b in by_platform.values():
        b["size_human"] = format_bytes(b["size_bytes"])
    sorted_platforms = dict(sorted(by_platform.items(), key=lambda kv: kv[1]["size_bytes"], reverse=True))
    return {
        "updated_at": dup_snap["updated_at"],
        "duplicates_count": len(dups),
        "movies_count": movies_count,
        "series_count": series_count,
        "radarr_dups_count": movies_count,
        "radarr_dups_size_human": format_bytes(radarr_size),
        "sonarr_dups_count": series_count,
        "sonarr_dups_size_human": format_bytes(sonarr_size),
        "total_size_human": format_bytes(radarr_size + sonarr_size),
        "by_platform": sorted_platforms,
    }


def _merge_duplicates_payload(
    existing_payload: dict[str, Any] | None,
    new_payload: dict[str, Any],
    scanned_sources: set[str],
) -> dict[str, Any]:
    """Fusionne un scan partiel (Radarr seul ou Sonarr seul) avec le snapshot existant."""
    kept: list[dict[str, Any]] = []
    if existing_payload and scanned_sources != {"radarr", "sonarr"}:
        for d in existing_payload.get("duplicates") or []:
            if d.get("source") not in scanned_sources:
                kept.append(d)
    merged_dups = kept + list(new_payload.get("duplicates") or [])
    merged_dups.sort(key=lambda d: (-int(d.get("size_on_disk") or 0), str(d.get("title") or "").lower()))

    total_bytes = sum(int(d.get("size_on_disk") or 0) for d in merged_dups)
    movies_count = sum(1 for d in merged_dups if d.get("media_type") == "movie" or d.get("source") == "radarr")
    series_count = sum(1 for d in merged_dups if d.get("media_type") == "tv" or d.get("source") == "sonarr")
    by_platform: dict[str, dict[str, Any]] = {}
    for d in merged_dups:
        size = int(d.get("size_on_disk") or 0)
        is_movie = d.get("media_type") == "movie" or d.get("source") == "radarr"
        for plat in d.get("platforms") or []:
            b = by_platform.setdefault(plat, {"count": 0, "movies_count": 0, "series_count": 0, "size_bytes": 0})
            b["count"] += 1
            b["movies_count" if is_movie else "series_count"] += 1
            b["size_bytes"] += size
    for b in by_platform.values():
        b["size_human"] = format_bytes(b["size_bytes"])

    out = dict(new_payload)
    if existing_payload and "radarr" not in scanned_sources:
        out["radarr_scanned"] = existing_payload.get("radarr_scanned", 0)
    if existing_payload and "sonarr" not in scanned_sources:
        out["sonarr_scanned"] = existing_payload.get("sonarr_scanned", 0)
    out.update(
        {
            "duplicates": merged_dups,
            "duplicates_count": len(merged_dups),
            "movies_count": movies_count,
            "series_count": series_count,
            "total_size_bytes": total_bytes,
            "total_size_human": format_bytes(total_bytes),
            "by_platform": dict(sorted(by_platform.items(), key=lambda kv: kv[1]["size_bytes"], reverse=True)),
        }
    )
    return out


class ReplicarrApp:
    """État partagé thread-safe du serveur web Replicarr."""

    def __init__(self, *, env_path: Path = Path(".env"), config_path: Path | None = None) -> None:
        self.env_path = env_path
        self.config_path_override = config_path
        self._lock = threading.RLock()
        self._job_lock = threading.Lock()
        self.job_state: dict[str, Any] = {
            "running": False,
            "kind": None,
            "started_at": None,
            "finished_at": None,
            "last_result": None,
            "last_error": None,
        }
        initial = self.get_settings()
        self.store = StateStore(initial.state_db_path)
        self.scheduler = CronScheduler(
            get_config=lambda: (self.get_settings().schedule.enabled, self.get_settings().schedule.cron),
            job_callback=self._run_scheduled_job,
        )

    def close(self) -> None:
        self.scheduler.stop()
        self.store.close()

    def get_settings(self) -> Any:
        return load_settings(env_path=self.env_path, config_path=self.config_path_override)

    def get_platforms_path(self, settings: Any | None = None, *, for_write: bool = False) -> Path:
        s = settings or self.get_settings()
        if self.config_path_override is not None:
            return self.config_path_override
        persisted = s.data_dir / "platforms.json"
        if for_write or persisted.is_file():
            return persisted
        return s.config_path

    def get_effective_platforms_config(self, settings: Any | None = None) -> Any:
        s = settings or self.get_settings()
        base = load_platforms_config(self.get_platforms_path(s))
        return apply_config_overrides(
            base,
            region=s.region_override or None,
            language=s.language_override or None,
            offer_types=s.offer_types_override or None,
            tag_prefix=s.tag_prefix_override,
            include_libraries=s.include_libraries_override or None,
            exclude_libraries=s.exclude_libraries_override or None,
        )

    def _record_service_last_scan(self, services: tuple[str, ...], ts_iso: str | None = None) -> None:
        ts = ts_iso or datetime.now(timezone.utc).isoformat()
        snap = self.store.get_snapshot("service_last_scans")
        data = dict(snap["payload"]) if snap and isinstance(snap.get("payload"), dict) else {}
        for svc in services:
            data[svc] = ts
        self.store.save_snapshot("service_last_scans", data)

    def _get_service_last_scans(self, dup_snap: dict[str, Any] | None, recent_runs: list[dict[str, Any]]) -> dict[str, str | None]:
        snap = self.store.get_snapshot("service_last_scans")
        stored = dict(snap["payload"]) if snap and isinstance(snap.get("payload"), dict) else {}
        jf_ts = stored.get("jellyfin")
        if not jf_ts:
            for r in recent_runs:
                if not str(r.get("trigger", "")).endswith(("radarr", "sonarr")) and r.get("summary", {}).get("kind") != "duplicates":
                    jf_ts = r.get("started_at")
                    break
        rd_ts = stored.get("radarr")
        sn_ts = stored.get("sonarr")
        if dup_snap:
            d_payload = dup_snap.get("payload") or {}
            if not rd_ts and int(d_payload.get("radarr_scanned") or 0) > 0:
                rd_ts = dup_snap.get("updated_at")
            if not sn_ts and int(d_payload.get("sonarr_scanned") or 0) > 0:
                sn_ts = dup_snap.get("updated_at")
        return {"jellyfin": jf_ts, "radarr": rd_ts, "sonarr": sn_ts}

    def _run_scheduled_job(self) -> None:
        settings = self.get_settings()
        sched = settings.schedule
        self.start_sync_job(
            apply=sched.apply,
            trigger="cron",
            refresh_duplicates=sched.refresh_duplicates,
            send_notifications=sched.notify,
        )

    def start_sync_job(
        self,
        *,
        apply: bool = False,
        limit: int | None = None,
        trigger: str = "web",
        refresh_duplicates: bool = False,
        send_notifications: bool = False,
    ) -> bool:
        if not self._job_lock.acquire(blocking=False):
            return False

        def worker() -> None:
            started = datetime.now(timezone.utc).isoformat()
            with self._lock:
                self.job_state.update(
                    {
                        "running": True,
                        "kind": "sync",
                        "started_at": started,
                        "finished_at": None,
                        "last_error": None,
                    }
                )
            try:
                settings = self.get_settings()
                cfg = self.get_effective_platforms_config(settings)
                if not settings.has_tmdb_credentials or not settings.has_jellyfin_credentials:
                    raise RuntimeError("Clés API TMDB / Jellyfin manquantes.")
                jf = JellyfinClient(
                    settings.jellyfin_url,
                    settings.jellyfin_api_key,
                    user_id=settings.jellyfin_user_id,
                    timeout=settings.http_timeout,
                )
                tmdb = TmdbClient(
                    api_key=settings.tmdb_api_key,
                    read_access_token=settings.tmdb_read_access_token,
                    base_url=settings.tmdb_base_url,
                    rate_delay=settings.tmdb_rate_delay,
                    cache_ttl=settings.tmdb_cache_ttl,
                    not_found_ttl=settings.tmdb_not_found_ttl,
                    timeout=settings.http_timeout,
                    max_retries=settings.max_retries,
                    store=self.store,
                )
                report = run_sync(
                    jellyfin=jf,
                    tmdb=tmdb,
                    store=self.store,
                    config=cfg,
                    backups_dir=settings.backups_dir,
                    apply=apply,
                    limit=limit,
                    trigger=trigger,
                )
                summary = report.to_summary_dict()
                self._record_service_last_scan(("jellyfin",))
                dup_dict: dict[str, Any] | None = None
                if refresh_duplicates and (settings.has_radarr_credentials or settings.has_sonarr_credentials):
                    radarr = (
                        RadarrClient(settings.radarr_url, settings.radarr_api_key, timeout=settings.http_timeout)
                        if settings.has_radarr_credentials
                        else None
                    )
                    sonarr = (
                        SonarrClient(settings.sonarr_url, settings.sonarr_api_key, timeout=settings.http_timeout)
                        if settings.has_sonarr_credentials
                        else None
                    )
                    dup_report = build_duplicates_report(
                        config=cfg,
                        tmdb=tmdb,
                        radarr=radarr,
                        sonarr=sonarr,
                        use_cache=True,
                    )
                    dup_dict = dup_report.to_dict()
                    self.store.save_snapshot("duplicates", dup_dict)

                if send_notifications:
                    title, msg = format_sync_notification(summary, dup_dict)
                    has_changes = bool(summary.get("updated") or summary.get("would_update"))
                    dispatch_notification(settings.notifications, title, msg, event="sync_complete", has_changes=has_changes)
                    if dup_dict and dup_dict.get("duplicates_count", 0) > 0:
                        dispatch_notification(
                            settings.notifications,
                            f"Replicarr — {dup_dict['duplicates_count']} doublon(s) détecté(s)",
                            f"Espace potentiellement libérable : {dup_dict['total_size_human']}\n{JUSTWATCH_ATTRIBUTION}",
                            event="duplicates_found",
                        )

                with self._lock:
                    self.job_state.update(
                        {
                            "running": False,
                            "finished_at": datetime.now(timezone.utc).isoformat(),
                            "last_result": summary,
                        }
                    )
            except Exception as exc:
                logger.exception("Erreur job sync web : %s", exc)
                with self._lock:
                    self.job_state.update(
                        {
                            "running": False,
                            "finished_at": datetime.now(timezone.utc).isoformat(),
                            "last_error": str(exc),
                        }
                    )
                try:
                    settings = self.get_settings()
                    dispatch_notification(
                        settings.notifications,
                        "Replicarr — Erreur de synchronisation",
                        str(exc),
                        event="error",
                    )
                except Exception:
                    pass
            finally:
                self._job_lock.release()

        threading.Thread(target=worker, name="replicarr-sync-job", daemon=True).start()
        return True

    def refresh_service_counts(self) -> dict[str, Any]:
        """Récupère en lecture seule le nombre de films/séries de Jellyfin, Radarr et Sonarr."""
        settings = self.get_settings()
        result: dict[str, Any] = {
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "jellyfin": None,
            "radarr": None,
            "sonarr": None,
        }
        if settings.has_jellyfin_credentials:
            try:
                counts = JellyfinClient(
                    settings.jellyfin_url,
                    settings.jellyfin_api_key,
                    user_id=settings.jellyfin_user_id,
                    timeout=settings.http_timeout,
                ).get_item_counts()
                result["jellyfin"] = {"ok": True, **counts}
            except JellyfinError as exc:
                result["jellyfin"] = {"ok": False, "error": str(exc)}
        if settings.has_radarr_credentials:
            try:
                movies = RadarrClient(
                    settings.radarr_url, settings.radarr_api_key, timeout=settings.http_timeout
                ).get_movies()
                with_files = [m for m in movies if m.has_file]
                total_size = sum(m.size_on_disk for m in with_files)
                result["radarr"] = {
                    "ok": True,
                    "movies": len(movies),
                    "with_files": len(with_files),
                    "total_size_bytes": total_size,
                    "total_size_human": format_bytes(total_size),
                }
            except ArrError as exc:
                result["radarr"] = {"ok": False, "error": str(exc)}
        if settings.has_sonarr_credentials:
            try:
                series = SonarrClient(
                    settings.sonarr_url, settings.sonarr_api_key, timeout=settings.http_timeout
                ).get_series()
                with_files = [s for s in series if s.has_file]
                total_size = sum(s.size_on_disk for s in with_files)
                ep_files = sum(int(s.episode_file_count or 0) for s in series)
                result["sonarr"] = {
                    "ok": True,
                    "series": len(series),
                    "with_files": len(with_files),
                    "episode_files": ep_files,
                    "total_size_bytes": total_size,
                    "total_size_human": format_bytes(total_size),
                }
            except ArrError as exc:
                result["sonarr"] = {"ok": False, "error": str(exc)}
        self.store.save_snapshot("service_counts", result)
        return result

    def start_duplicates_job(
        self,
        *,
        use_cache: bool = True,
        notify: bool = False,
        sources: tuple[str, ...] = ("radarr", "sonarr"),
    ) -> bool:
        if not self._job_lock.acquire(blocking=False):
            return False
        selected = {s.lower() for s in sources if s.lower() in {"radarr", "sonarr"}}
        if not selected:
            self._job_lock.release()
            raise ValueError("Aucune source valide (radarr ou sonarr).")

        def worker() -> None:
            started = datetime.now(timezone.utc).isoformat()
            kind = "duplicates" if selected == {"radarr", "sonarr"} else f"duplicates:{','.join(sorted(selected))}"
            with self._lock:
                self.job_state.update(
                    {
                        "running": True,
                        "kind": kind,
                        "started_at": started,
                        "finished_at": None,
                        "last_error": None,
                    }
                )
            try:
                settings = self.get_settings()
                cfg = self.get_effective_platforms_config(settings)
                if not settings.has_tmdb_credentials:
                    raise RuntimeError("Clé API TMDB manquante.")
                radarr = (
                    RadarrClient(settings.radarr_url, settings.radarr_api_key, timeout=settings.http_timeout)
                    if "radarr" in selected and settings.has_radarr_credentials
                    else None
                )
                sonarr = (
                    SonarrClient(settings.sonarr_url, settings.sonarr_api_key, timeout=settings.http_timeout)
                    if "sonarr" in selected and settings.has_sonarr_credentials
                    else None
                )
                if radarr is None and sonarr is None:
                    raise RuntimeError(f"Service non configuré : {', '.join(sorted(selected))}.")
                tmdb = TmdbClient(
                    api_key=settings.tmdb_api_key,
                    read_access_token=settings.tmdb_read_access_token,
                    base_url=settings.tmdb_base_url,
                    rate_delay=settings.tmdb_rate_delay,
                    cache_ttl=settings.tmdb_cache_ttl,
                    not_found_ttl=settings.tmdb_not_found_ttl,
                    timeout=settings.http_timeout,
                    max_retries=settings.max_retries,
                    store=self.store,
                )
                rep = build_duplicates_report(
                    config=cfg,
                    tmdb=tmdb,
                    radarr=radarr,
                    sonarr=sonarr,
                    use_cache=use_cache,
                )
                prev_snap = self.store.get_snapshot("duplicates")
                payload = _merge_duplicates_payload(
                    prev_snap["payload"] if prev_snap else None,
                    rep.to_dict(),
                    selected,
                )
                self.store.save_snapshot("duplicates", payload)
                self._record_service_last_scan(tuple(sorted(selected)))
                run_id = datetime.now(timezone.utc).strftime("dup_%Y%m%dT%H%M%S_%fZ")
                scanned_count = (
                    (int(rep.radarr_scanned) if "radarr" in selected else 0)
                    + (int(rep.sonarr_scanned) if "sonarr" in selected else 0)
                )
                self.store.record_run(
                    run_id,
                    trigger=f"scan:{'+'.join(sorted(selected))}",
                    dry_run=True,
                    region=cfg.region,
                    summary={
                        "kind": "duplicates",
                        "sources": sorted(selected),
                        "total_scanned": scanned_count,
                        "duplicates_count": len(rep.duplicates),
                        "movies_count": sum(1 for d in rep.duplicates if d.media_type == "movie"),
                        "series_count": sum(1 for d in rep.duplicates if d.media_type == "tv"),
                        "total_size_human": format_bytes(sum(d.size_on_disk for d in rep.duplicates)),
                        "errors": len(rep.errors),
                    },
                )
                try:
                    self.refresh_service_counts()
                except Exception:
                    pass
                if notify and payload.get("duplicates_count", 0) > 0:
                    dispatch_notification(
                        settings.notifications,
                        f"Replicarr — {payload['duplicates_count']} doublon(s) Radarr/Sonarr",
                        f"Espace potentiellement libérable : {payload['total_size_human']}\n{JUSTWATCH_ATTRIBUTION}",
                        event="duplicates_found",
                    )
                with self._lock:
                    self.job_state.update(
                        {
                            "running": False,
                            "finished_at": datetime.now(timezone.utc).isoformat(),
                            "last_result": {
                                "kind": "duplicates",
                                "sources": sorted(selected),
                                "duplicates_count": payload["duplicates_count"],
                                "movies_count": payload["movies_count"],
                                "series_count": payload["series_count"],
                                "total_size_human": payload["total_size_human"],
                            },
                        }
                    )
            except Exception as exc:
                logger.exception("Erreur scan doublons : %s", exc)
                with self._lock:
                    self.job_state.update(
                        {
                            "running": False,
                            "finished_at": datetime.now(timezone.utc).isoformat(),
                            "last_error": str(exc),
                        }
                    )
            finally:
                self._job_lock.release()

        threading.Thread(target=worker, name="replicarr-duplicates-job", daemon=True).start()
        return True

    def update_settings_partial(self, patch: dict[str, Any]) -> dict[str, Any]:
        settings = self.get_settings()
        path = settings.settings_json_path
        with self._lock:
            raw = _load_raw_settings_json(path)

            if isinstance(patch.get("tmdb"), dict):
                src = patch["tmdb"]
                cur = raw.setdefault("tmdb", {})
                if "base_url" in src:
                    cur["base_url"] = _normalize_service_url(src["base_url"], "TMDB")
                if "api_key" in src or src.get("clear_api_key"):
                    cur["api_key"] = _merge_secret(
                        str(cur.get("api_key", "")),
                        src.get("api_key"),
                        clear=bool(src.get("clear_api_key")),
                    )
                if "read_access_token" in src or src.get("clear_read_access_token"):
                    cur["read_access_token"] = _merge_secret(
                        str(cur.get("read_access_token", "")),
                        src.get("read_access_token"),
                        clear=bool(src.get("clear_read_access_token")),
                    )
                for num_key in ("rate_delay", "cache_ttl", "not_found_ttl"):
                    if num_key in src and src[num_key] != "" and src[num_key] is not None:
                        cleaned_num = str(src[num_key]).strip().replace(",", ".")
                        val = float(cleaned_num) if num_key == "rate_delay" else int(float(cleaned_num))
                        if val < 0:
                            raise ValueError(f"{num_key} doit être >= 0")
                        cur[num_key] = val

            for svc in ("jellyfin", "radarr", "sonarr"):
                if isinstance(patch.get(svc), dict):
                    src = patch[svc]
                    cur = raw.setdefault(svc, {})
                    if "url" in src:
                        cur["url"] = _normalize_service_url(src["url"], svc.capitalize())
                    if "api_key" in src or src.get("clear_api_key"):
                        cur["api_key"] = _merge_secret(
                            str(cur.get("api_key", "")),
                            src.get("api_key"),
                            clear=bool(src.get("clear_api_key")),
                        )
                    if svc == "jellyfin" and "user_id" in src:
                        cur["user_id"] = str(src["user_id"]).strip()

            if isinstance(patch.get("schedule"), dict):
                src = patch["schedule"]
                cur = raw.setdefault("schedule", {})
                if "cron" in src:
                    expr = str(src["cron"]).strip()
                    CronExpression(expr)  # valide immédiatement
                    cur["cron"] = expr
                for flag in ("enabled", "apply", "notify", "refresh_duplicates"):
                    if flag in src:
                        cur[flag] = bool(src[flag])

            if isinstance(patch.get("notifications"), dict):
                src = patch["notifications"]
                cur = raw.setdefault("notifications", {})
                for flag in ("on_sync_complete", "on_changes_only", "on_duplicates_found", "on_error"):
                    if flag in src:
                        cur[flag] = bool(src[flag])
                for ch_name in ("ntfy", "discord", "gotify", "telegram", "webhook"):
                    if isinstance(src.get(ch_name), dict):
                        ch_src = src[ch_name]
                        ch_cur = cur.setdefault(ch_name, {})
                        if "enabled" in ch_src:
                            ch_cur["enabled"] = bool(ch_src["enabled"])
                        for text_k in ("url", "topic", "chat_id", "priority"):
                            if text_k in ch_src:
                                val = str(ch_src[text_k]).strip()
                                ch_cur[text_k] = val.rstrip("/") if text_k == "url" else val
                        if "token" in ch_src or ch_src.get("clear_token"):
                            ch_cur["token"] = _merge_secret(
                                str(ch_cur.get("token", "")),
                                ch_src.get("token"),
                                clear=bool(ch_src.get("clear_token")),
                            )

            save_settings_json(path, raw)
        return self.get_settings().to_public_dict()


def _make_handler(app: ReplicarrApp, *, base_path_override: str | None = None) -> type[BaseHTTPRequestHandler]:
    def _effective_base_path() -> str:
        if base_path_override is not None:
            return normalize_base_path(base_path_override)
        return normalize_base_path(app.get_settings().web_base_path)

    def _strip_base_path(raw_path: str) -> str:
        bp = _effective_base_path()
        if not bp:
            return raw_path
        if raw_path == bp:
            return "/"
        if raw_path.startswith(bp + "/"):
            return raw_path[len(bp) :]
        return raw_path

    def _render_index_html() -> bytes:
        html = (_UI_DIR / "index.html").read_text(encoding="utf-8")
        bp = _effective_base_path()
        inject = f"<script>window.__REPLICARR_BASE__ = {json.dumps(bp)};</script>"
        if "</head>" in html:
            html = html.replace("</head>", f"  {inject}\n</head>", 1)
        else:
            html = inject + html
        return html.encode("utf-8")

    class ReplicarrHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            logger.debug("HTTP %s - %s", self.address_string(), format % args)

        def _send_json(self, payload: Any, status: int = 200) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def _send_bytes(self, body: bytes, content_type: str, filename: str | None = None, status: int = 200) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            if filename:
                self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
            self.end_headers()
            self.wfile.write(body)

        def _check_auth(self) -> bool:
            settings = app.get_settings()
            if not settings.web_password:
                return True
            header = self.headers.get("Authorization", "")
            if not header.startswith("Basic "):
                self._require_auth()
                return False
            try:
                decoded = base64.b64decode(header[6:].strip()).decode("utf-8")
                user, pwd = decoded.split(":", 1)
            except Exception:
                self._require_auth()
                return False
            ok = hmac.compare_digest(user, settings.web_username) and hmac.compare_digest(pwd, settings.web_password)
            if not ok:
                self._require_auth()
                return False
            return True

        def _require_auth(self) -> None:
            self.send_response(HTTPStatus.UNAUTHORIZED)
            self.send_header("WWW-Authenticate", f'Basic realm="{APP_NAME}"')
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"Authentification requise")

        def _check_csrf(self) -> bool:
            # Exige l'en-tête personnalisé sur les mutations JSON depuis l'UI / API
            if self.headers.get("X-Replicarr-Request") != "1":
                self._send_json({"error": "En-tête CSRF X-Replicarr-Request: 1 manquant."}, status=403)
                return False
            return True

        def _read_json_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or "0")
            if length > 2 * 1024 * 1024:
                raise ValueError("Payload trop volumineux.")
            raw = self.rfile.read(length).decode("utf-8") if length > 0 else "{}"
            parsed = json.loads(raw or "{}")
            if not isinstance(parsed, dict):
                raise ValueError("Objet JSON attendu.")
            return parsed

        def do_GET(self) -> None:
            if not self._check_auth():
                return
            parsed = urllib.parse.urlparse(self.path)
            path = _strip_base_path(parsed.path)
            qs = urllib.parse.parse_qs(parsed.query)

            if path in {"/", "/index.html"}:
                self._send_bytes(_render_index_html(), "text/html; charset=utf-8")
                return

            if path == "/api/status":
                settings = app.get_settings()
                cfg = app.get_effective_platforms_config(settings)
                stats = app.store.get_stats()
                runs = app.store.get_recent_runs(limit=15)
                dup_snap = app.store.get_snapshot("duplicates")
                counts_snap = app.store.get_snapshot("service_counts")
                # Fallback rétrocompatible : affiche le dernier scan doublons si runs_history est encore vide
                if not runs and dup_snap:
                    dp = dup_snap.get("payload") or {}
                    sources = []
                    if int(dp.get("radarr_scanned") or 0) > 0:
                        sources.append("radarr")
                    if int(dp.get("sonarr_scanned") or 0) > 0:
                        sources.append("sonarr")
                    if sources:
                        runs = [
                            {
                                "run_id": "legacy_duplicates",
                                "started_at": dup_snap["updated_at"],
                                "trigger": f"scan:{'+'.join(sources)}",
                                "dry_run": True,
                                "region": dp.get("region", cfg.region),
                                "summary": {
                                    "kind": "duplicates",
                                    "sources": sources,
                                    "total_scanned": int(dp.get("radarr_scanned") or 0) + int(dp.get("sonarr_scanned") or 0),
                                    "duplicates_count": int(dp.get("duplicates_count") or len(dp.get("duplicates") or [])),
                                    "errors": len(dp.get("errors") or []),
                                },
                            }
                        ]
                backup_runs = (
                    sorted((p.name for p in settings.backups_dir.iterdir() if p.is_dir()), reverse=True)
                    if settings.backups_dir.is_dir()
                    else []
                )
                with app._lock:
                    job = dict(app.job_state)
                self._send_json(
                    {
                        "app": APP_NAME,
                        "version": __version__,
                        "attribution": cfg.attribution or JUSTWATCH_ATTRIBUTION,
                        "region": cfg.region,
                        "offer_types": list(cfg.offer_types),
                        "services": {
                            "tmdb": settings.has_tmdb_credentials,
                            "jellyfin": settings.has_jellyfin_credentials,
                            "radarr": settings.has_radarr_credentials,
                            "sonarr": settings.has_sonarr_credentials,
                        },
                        "service_counts": counts_snap["payload"] if counts_snap else None,
                        "service_last_scans": app._get_service_last_scans(dup_snap, runs),
                        "schedule": {
                            **settings.schedule.to_dict(),
                            "next_run": app.scheduler.next_run_iso(),
                        },
                        "job": job,
                        "stats": stats,
                        "backup_runs_count": len(backup_runs),
                        "recent_runs": runs,
                        "duplicates_summary": _summarize_duplicates_snapshot(dup_snap),
                    }
                )
                return

            if path == "/api/config":
                settings = app.get_settings()
                pub = settings.to_public_dict()
                checks_snap = app.store.get_snapshot("service_checks")
                checks = checks_snap["payload"] if checks_snap and isinstance(checks_snap.get("payload"), dict) else {}
                for svc in ("tmdb", "jellyfin", "radarr", "sonarr"):
                    pub[svc]["last_check"] = checks.get(svc)
                self._send_json(pub)
                return

            if path == "/api/platforms":
                settings = app.get_settings()
                cfg = load_platforms_config(app.get_platforms_path(settings))
                self._send_json(cfg.to_dict())
                return

            if path == "/api/duplicates":
                snap = app.store.get_snapshot("duplicates")
                if not snap:
                    self._send_json({"updated_at": None, "duplicates": [], "duplicates_count": 0, "total_size_human": "0 o", "by_platform": {}})
                    return
                self._send_json({"updated_at": snap["updated_at"], **snap["payload"]})
                return

            if path == "/api/duplicates/export":
                fmt = (qs.get("format", ["csv"])[0] or "csv").lower()
                snap = app.store.get_snapshot("duplicates")
                payload = snap["payload"] if snap else {"duplicates": []}
                if fmt == "json":
                    self._send_bytes(
                        json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8"),
                        "application/json; charset=utf-8",
                        filename="replicarr-doublons.json",
                    )
                else:
                    self._send_bytes(
                        export_duplicates_csv(payload).encode("utf-8"),
                        "text/csv; charset=utf-8",
                        filename="replicarr-doublons.csv",
                    )
                return

            if path == "/api/providers/discover":
                settings = app.get_settings()
                if not settings.has_tmdb_credentials:
                    self._send_json({"error": "Clé API TMDB manquante."}, status=400)
                    return
                cfg = app.get_effective_platforms_config(settings)
                region = (qs.get("region", [cfg.region])[0] or cfg.region).upper()
                language = qs.get("language", [cfg.language])[0] or cfg.language
                search = (qs.get("search", [""])[0] or "").strip().lower()
                try:
                    tmdb = TmdbClient(
                        api_key=settings.tmdb_api_key,
                        read_access_token=settings.tmdb_read_access_token,
                        base_url=settings.tmdb_base_url,
                        rate_delay=settings.tmdb_rate_delay,
                        timeout=settings.http_timeout,
                    )
                    merged: dict[int, dict[str, Any]] = {}
                    for kind in ("movie", "tv"):
                        for row in tmdb.list_watch_providers(kind, region=region, language=language):
                            pid = row.get("provider_id")
                            if not isinstance(pid, int):
                                continue
                            entry = merged.setdefault(
                                pid,
                                {"provider_id": pid, "provider_name": str(row.get("provider_name", "")), "media_types": []},
                            )
                            if kind not in entry["media_types"]:
                                entry["media_types"].append(kind)
                    rows = sorted(merged.values(), key=lambda r: (r["provider_name"].lower(), r["provider_id"]))
                    if search:
                        rows = [r for r in rows if search in r["provider_name"].lower()]
                    self._send_json({"region": region, "language": language, "providers": rows, "attribution": JUSTWATCH_ATTRIBUTION})
                except TmdbError as exc:
                    self._send_json({"error": str(exc)}, status=502)
                return

            if path == "/api/providers/verify":
                settings = app.get_settings()
                if not settings.has_tmdb_credentials:
                    self._send_json({"error": "Clé API TMDB manquante."}, status=400)
                    return
                cfg = app.get_effective_platforms_config(settings)
                try:
                    tmdb = TmdbClient(
                        api_key=settings.tmdb_api_key,
                        read_access_token=settings.tmdb_read_access_token,
                        base_url=settings.tmdb_base_url,
                        rate_delay=settings.tmdb_rate_delay,
                        timeout=settings.http_timeout,
                    )
                    res = verify_configured_providers(
                        cfg,
                        tmdb.list_watch_providers("movie", region=cfg.region, language=cfg.language),
                        tmdb.list_watch_providers("tv", region=cfg.region, language=cfg.language),
                    )
                    self._send_json(
                        {
                            "region": res.region,
                            "matches": list(res.matches),
                            "missing": list(res.missing),
                            "variants": list(res.variants),
                            "attribution": JUSTWATCH_ATTRIBUTION,
                        }
                    )
                except TmdbError as exc:
                    self._send_json({"error": str(exc)}, status=502)
                return

            if path == "/api/logs":
                limit = int(qs.get("lines", ["120"])[0] or "120")
                settings = app.get_settings()
                self._send_json({"lines": _tail_log_file(settings.log_file, lines=limit)})
                return

            self._send_json({"error": "Route introuvable"}, status=404)

        def do_PUT(self) -> None:
            if not self._check_auth() or not self._check_csrf():
                return
            path = _strip_base_path(urllib.parse.urlparse(self.path).path)
            try:
                body = self._read_json_body()
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=400)
                return

            if path == "/api/config":
                try:
                    updated = app.update_settings_partial(body)
                    self._send_json({"ok": True, "config": updated})
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, status=400)
                return

            if path == "/api/platforms":
                try:
                    settings = app.get_settings()
                    cfg = load_platforms_config_from_dict(body)
                    save_platforms_config(app.get_platforms_path(settings, for_write=True), cfg)
                    self._send_json({"ok": True, "platforms": cfg.to_dict()})
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, status=400)
                return

            self._send_json({"error": "Route introuvable"}, status=404)

        def do_POST(self) -> None:
            if not self._check_auth() or not self._check_csrf():
                return
            path = _strip_base_path(urllib.parse.urlparse(self.path).path)
            try:
                body = self._read_json_body()
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=400)
                return

            if path == "/api/sync/run":
                apply = bool(body.get("apply", False))
                limit = int(body["limit"]) if body.get("limit") not in (None, "") else None
                refresh_dups = bool(body.get("refresh_duplicates", False))
                notify = bool(body.get("notify", False))
                started = app.start_sync_job(
                    apply=apply,
                    limit=limit,
                    trigger="web",
                    refresh_duplicates=refresh_dups,
                    send_notifications=notify,
                )
                if not started:
                    self._send_json({"error": "Une tâche est déjà en cours."}, status=409)
                    return
                self._send_json({"ok": True, "started": True}, status=202)
                return

            if path == "/api/services/refresh":
                counts = app.refresh_service_counts()
                self._send_json({"ok": True, "service_counts": counts})
                return

            if path == "/api/duplicates/scan":
                use_cache = bool(body.get("use_cache", True))
                notify = bool(body.get("notify", False))
                raw_sources = body.get("sources")
                if isinstance(raw_sources, list) and raw_sources:
                    sources = tuple(str(s).strip().lower() for s in raw_sources)
                elif isinstance(body.get("source"), str) and body["source"].strip():
                    sources = (body["source"].strip().lower(),)
                else:
                    sources = ("radarr", "sonarr")
                try:
                    started = app.start_duplicates_job(use_cache=use_cache, notify=notify, sources=sources)
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, status=400)
                    return
                if not started:
                    self._send_json({"error": "Une tâche est déjà en cours."}, status=409)
                    return
                self._send_json({"ok": True, "started": True, "sources": list(sources)}, status=202)
                return

            if path == "/api/test/service":
                service = str(body.get("service", "")).strip().lower()
                settings = app.get_settings()

                def _record_check(svc: str, ok: bool, info: str = "", error: str = "") -> None:
                    if svc not in {"tmdb", "jellyfin", "radarr", "sonarr"}:
                        return
                    snap = app.store.get_snapshot("service_checks")
                    data = dict(snap["payload"]) if snap and isinstance(snap.get("payload"), dict) else {}
                    data[svc] = {
                        "ok": ok,
                        "info": info,
                        "error": error,
                        "checked_at": datetime.now(timezone.utc).isoformat(),
                    }
                    app.store.save_snapshot("service_checks", data)

                try:
                    if service == "tmdb":
                        api_key = _merge_secret(settings.tmdb_api_key, body.get("api_key"))
                        read_tok = _merge_secret(settings.tmdb_read_access_token, body.get("read_access_token"))
                        base_url = _normalize_service_url(body.get("base_url"), "TMDB") or settings.tmdb_base_url
                        if not (api_key or read_tok):
                            raise ValueError("Clé API TMDB manquante (collez-la dans le champ puis réessayez).")
                        res = TmdbClient(
                            api_key=api_key,
                            read_access_token=read_tok,
                            base_url=base_url,
                            rate_delay=0.0,
                            timeout=settings.http_timeout,
                        ).test_connection()
                        _record_check("tmdb", True, info="OK")
                        self._send_json({"ok": True, "service": "tmdb", "detail": res})
                    elif service == "jellyfin":
                        jf_url = _normalize_service_url(body.get("url"), "Jellyfin") or settings.jellyfin_url
                        jf_key = _merge_secret(settings.jellyfin_api_key, body.get("api_key"))
                        jf_user = str(body.get("user_id") if body.get("user_id") is not None else settings.jellyfin_user_id).strip()
                        if not jf_url or not jf_key:
                            raise ValueError("URL ou clé API Jellyfin manquante (saisissez-les puis réessayez).")
                        jf = JellyfinClient(
                            jf_url,
                            jf_key,
                            user_id=jf_user,
                            timeout=settings.http_timeout,
                        )
                        info = jf.get_system_info()
                        libs = jf.get_libraries()
                        ver = f"v{info['Version']}" if info.get("Version") else "OK"
                        _record_check("jellyfin", True, info=ver)
                        self._send_json(
                            {
                                "ok": True,
                                "service": "jellyfin",
                                "detail": {
                                    "server_name": info.get("ServerName"),
                                    "version": info.get("Version"),
                                    "libraries": [lib["name"] for lib in libs],
                                },
                            }
                        )
                    elif service == "radarr":
                        r_url = _normalize_service_url(body.get("url"), "Radarr") or settings.radarr_url
                        r_key = _merge_secret(settings.radarr_api_key, body.get("api_key"))
                        if not r_url or not r_key:
                            raise ValueError("URL ou clé API Radarr manquante (saisissez-les puis réessayez).")
                        info = RadarrClient(r_url, r_key, timeout=settings.http_timeout).get_system_status()
                        ver = f"v{info['version']}" if info.get("version") else "OK"
                        _record_check("radarr", True, info=ver)
                        self._send_json({"ok": True, "service": "radarr", "detail": {"version": info.get("version")}})
                    elif service == "sonarr":
                        s_url = _normalize_service_url(body.get("url"), "Sonarr") or settings.sonarr_url
                        s_key = _merge_secret(settings.sonarr_api_key, body.get("api_key"))
                        if not s_url or not s_key:
                            raise ValueError("URL ou clé API Sonarr manquante (saisissez-les puis réessayez).")
                        info = SonarrClient(s_url, s_key, timeout=settings.http_timeout).get_system_status()
                        ver = f"v{info['version']}" if info.get("version") else "OK"
                        _record_check("sonarr", True, info=ver)
                        self._send_json({"ok": True, "service": "sonarr", "detail": {"version": info.get("version")}})
                    else:
                        self._send_json({"error": f"Service inconnu : {service!r}"}, status=400)
                except (ValueError, TmdbError, JellyfinError, ArrError) as exc:
                    _record_check(service, False, error=str(exc))
                    self._send_json({"ok": False, "service": service, "error": str(exc)}, status=400)
                return

            if path == "/api/test/notification":
                channel = str(body.get("channel", "")).strip().lower()
                settings = app.get_settings()
                try:
                    notifs = settings.notifications
                    if isinstance(body.get("config"), dict):
                        from dataclasses import replace as dc_replace
                        ch_src = body["config"]
                        ch_cur = notifs.channel(channel)
                        ch_upd = dc_replace(
                            ch_cur,
                            url=_normalize_service_url(ch_src.get("url"), channel.capitalize()) if "url" in ch_src else ch_cur.url,
                            topic=str(ch_src["topic"]).strip() if "topic" in ch_src else ch_cur.topic,
                            chat_id=str(ch_src["chat_id"]).strip() if "chat_id" in ch_src else ch_cur.chat_id,
                            priority=str(ch_src["priority"]).strip() or ch_cur.priority if "priority" in ch_src else ch_cur.priority,
                            token=_merge_secret(ch_cur.token, ch_src.get("token")) if "token" in ch_src else ch_cur.token,
                        )
                        notifs = dc_replace(notifs, **{channel: ch_upd})
                    send_to_channel(
                        channel,
                        notifs,
                        "Replicarr — Notification de test",
                        f"Canal « {channel} » opérationnel.\n{JUSTWATCH_ATTRIBUTION}",
                    )
                    self._send_json({"ok": True, "channel": channel})
                except (ValueError, NotificationError) as exc:
                    self._send_json({"ok": False, "channel": channel, "error": str(exc)}, status=400)
                return

            self._send_json({"error": "Route introuvable"}, status=404)

    return ReplicarrHandler


def serve_web(
    *,
    env_path: Path = Path(".env"),
    config_path: Path | None = None,
    host: str | None = None,
    port: int | None = None,
    base_path: str | None = None,
) -> None:
    app = ReplicarrApp(env_path=env_path, config_path=config_path)
    settings = app.get_settings()
    bind_host = host or settings.web_host or DEFAULT_WEB_HOST
    bind_port = port if port is not None else (settings.web_port or DEFAULT_WEB_PORT)
    effective_base = normalize_base_path(base_path if base_path is not None else settings.web_base_path)
    app.scheduler.start()
    server = ThreadingHTTPServer((bind_host, bind_port), _make_handler(app, base_path_override=effective_base))
    logger.info(
        "Replicarr v%s démarré sur http://%s:%d%s",
        __version__,
        bind_host,
        bind_port,
        effective_base or "/",
    )
    if bind_host in {"0.0.0.0", "::"} and not settings.web_password:
        logger.warning(
            "Attention : serveur exposé sur %s sans REPLICARR_WEB_PASSWORD défini.",
            bind_host,
        )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logger.info("Arrêt de Replicarr...")
    finally:
        server.server_close()
        app.close()
