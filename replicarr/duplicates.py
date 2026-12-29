from __future__ import annotations

import csv
import io
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from replicarr import JUSTWATCH_ATTRIBUTION
from replicarr.arr import ArrError, ArrMediaItem, RadarrClient, SonarrClient
from replicarr.config import PlatformsConfig
from replicarr.tagger import compute_desired_tags
from replicarr.tmdb import TmdbClient, TmdbError

logger = logging.getLogger(__name__)


def format_bytes(num_bytes: int) -> str:
    """Formate une taille disque en unités lisibles (Ko/Mo/Go/To)."""
    size = float(max(num_bytes, 0))
    for unit in ("o", "Ko", "Mo", "Go", "To", "Po"):
        if size < 1024.0 or unit == "Po":
            if unit == "o":
                return f"{int(size)} {unit}"
            return f"{size:.2f} {unit}"
        size /= 1024.0
    return f"{size:.2f} Po"


@dataclass(frozen=True)
class DuplicateEntry:
    """Média local (Radarr/Sonarr) également disponible en streaming."""

    source: str  # radarr | sonarr
    media_type: str  # movie | tv
    arr_id: int
    title: str
    year: int | None
    tmdb_id: str
    size_on_disk: int
    quality_profile: str
    path: str
    platforms: tuple[str, ...]
    episode_file_count: int | None = None
    watch_link: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "media_type": self.media_type,
            "arr_id": self.arr_id,
            "title": self.title,
            "year": self.year,
            "tmdb_id": self.tmdb_id,
            "size_on_disk": self.size_on_disk,
            "size_human": format_bytes(self.size_on_disk),
            "quality_profile": self.quality_profile,
            "path": self.path,
            "platforms": list(self.platforms),
            "episode_file_count": self.episode_file_count,
            "watch_link": self.watch_link,
        }


@dataclass
class DuplicatesReport:
    """Récapitulatif en lecture seule des doublons streaming Radarr / Sonarr."""

    generated_at: str
    region: str
    offer_types: tuple[str, ...]
    attribution: str
    radarr_scanned: int = 0
    sonarr_scanned: int = 0
    skipped_no_tmdb: int = 0
    skipped_no_file: int = 0
    errors: list[str] = field(default_factory=list)
    duplicates: list[DuplicateEntry] = field(default_factory=list)

    @property
    def total_size_bytes(self) -> int:
        return sum(d.size_on_disk for d in self.duplicates)

    @property
    def by_platform(self) -> dict[str, dict[str, Any]]:
        stats: dict[str, dict[str, Any]] = {}
        for dup in self.duplicates:
            for plat in dup.platforms:
                bucket = stats.setdefault(
                    plat, {"count": 0, "movies_count": 0, "series_count": 0, "size_bytes": 0}
                )
                bucket["count"] += 1
                if dup.media_type == "movie":
                    bucket["movies_count"] += 1
                elif dup.media_type == "tv":
                    bucket["series_count"] += 1
                bucket["size_bytes"] += dup.size_on_disk
        for bucket in stats.values():
            bucket["size_human"] = format_bytes(bucket["size_bytes"])
        return dict(sorted(stats.items(), key=lambda kv: kv[1]["size_bytes"], reverse=True))

    def to_dict(self) -> dict[str, Any]:
        movies_count = sum(1 for d in self.duplicates if d.media_type == "movie")
        series_count = sum(1 for d in self.duplicates if d.media_type == "tv")
        return {
            "generated_at": self.generated_at,
            "region": self.region,
            "offer_types": list(self.offer_types),
            "attribution": self.attribution,
            "radarr_scanned": self.radarr_scanned,
            "sonarr_scanned": self.sonarr_scanned,
            "duplicates_count": len(self.duplicates),
            "movies_count": movies_count,
            "series_count": series_count,
            "total_size_bytes": self.total_size_bytes,
            "total_size_human": format_bytes(self.total_size_bytes),
            "skipped_no_tmdb": self.skipped_no_tmdb,
            "skipped_no_file": self.skipped_no_file,
            "by_platform": self.by_platform,
            "errors": list(self.errors),
            "duplicates": [d.to_dict() for d in self.duplicates],
        }


def build_duplicates_report(
    *,
    config: PlatformsConfig,
    tmdb: TmdbClient,
    radarr: RadarrClient | None = None,
    sonarr: SonarrClient | None = None,
    use_cache: bool = True,
    only_with_files: bool = True,
) -> DuplicatesReport:
    """Analyse Radarr et Sonarr en LECTURE SEULE et repère les doublons avec le streaming."""
    report = DuplicatesReport(
        generated_at=datetime.now(timezone.utc).isoformat(),
        region=config.region,
        offer_types=config.offer_types,
        attribution=config.attribution or JUSTWATCH_ATTRIBUTION,
    )

    candidates: list[tuple[ArrMediaItem, dict[int, str]]] = []

    if radarr is not None:
        try:
            profiles = radarr.get_quality_profiles()
        except ArrError as exc:
            logger.warning("Impossible de lire les profils Radarr : %s", exc)
            profiles = {}
        try:
            movies = radarr.get_movies()
            report.radarr_scanned = len(movies)
            candidates.extend((m, profiles) for m in movies)
        except ArrError as exc:
            msg = f"Radarr : {exc}"
            logger.error(msg)
            report.errors.append(msg)

    if sonarr is not None:
        try:
            profiles = sonarr.get_quality_profiles()
        except ArrError as exc:
            logger.warning("Impossible de lire les profils Sonarr : %s", exc)
            profiles = {}
        try:
            series = sonarr.get_series()
            report.sonarr_scanned = len(series)
            candidates.extend((s, profiles) for s in series)
        except ArrError as exc:
            msg = f"Sonarr : {exc}"
            logger.error(msg)
            report.errors.append(msg)

    for item, profiles in candidates:
        if only_with_files and not item.has_file:
            report.skipped_no_file += 1
            continue
        if not item.tmdb_id:
            report.skipped_no_tmdb += 1
            continue
        try:
            availability = tmdb.get_availability(
                item.media_type,
                item.tmdb_id,
                region=config.region,
                use_cache=use_cache,
            )
        except TmdbError as exc:
            report.errors.append(f"TMDB ({item.title}) : {exc}")
            continue

        desired = compute_desired_tags(availability.provider_ids_for(config.offer_types), config)
        if not desired:
            continue

        profile_name = (
            profiles.get(item.quality_profile_id, f"Profil {item.quality_profile_id}")
            if item.quality_profile_id is not None
            else ""
        )
        report.duplicates.append(
            DuplicateEntry(
                source=item.source,
                media_type=item.media_type,
                arr_id=item.arr_id,
                title=item.title,
                year=item.year,
                tmdb_id=item.tmdb_id,
                size_on_disk=item.size_on_disk,
                quality_profile=profile_name,
                path=item.path,
                platforms=tuple(sorted(desired.keys())),
                episode_file_count=item.episode_file_count,
                watch_link=availability.link,
            )
        )

    # Plus gros fichiers en premier pour repérer immédiatement l'espace récupérable
    report.duplicates.sort(key=lambda d: (-d.size_on_disk, d.title.lower()))
    return report


def export_duplicates_csv(report_dict: dict[str, Any]) -> str:
    """Exporte le récapitulatif des doublons en CSV UTF-8."""
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "source",
            "type",
            "title",
            "year",
            "tmdb_id",
            "size_bytes",
            "size_human",
            "quality_profile",
            "platforms",
            "episode_file_count",
            "path",
            "watch_link",
        ]
    )
    for d in report_dict.get("duplicates", []):
        writer.writerow(
            [
                d.get("source", ""),
                d.get("media_type", ""),
                d.get("title", ""),
                d.get("year") or "",
                d.get("tmdb_id", ""),
                d.get("size_on_disk", 0),
                d.get("size_human", ""),
                d.get("quality_profile", ""),
                " | ".join(d.get("platforms", [])),
                d.get("episode_file_count") if d.get("episode_file_count") is not None else "",
                d.get("path", ""),
                d.get("watch_link") or "",
            ]
        )
    return buf.getvalue()
