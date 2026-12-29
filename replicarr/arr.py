from __future__ import annotations

import json
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable


class ArrError(RuntimeError):
    """Erreur lors d'un appel en lecture seule à Radarr ou Sonarr (sans fuite de clé)."""


@dataclass(frozen=True)
class ArrMediaItem:
    """Représentation normalisée en lecture seule d'un film Radarr ou d'une série Sonarr."""

    source: str  # "radarr" | "sonarr"
    media_type: str  # "movie" | "tv"
    arr_id: int
    title: str
    year: int | None
    tmdb_id: str | None
    size_on_disk: int
    has_file: bool
    path: str
    quality_profile_id: int | None
    monitored: bool
    episode_file_count: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "media_type": self.media_type,
            "arr_id": self.arr_id,
            "title": self.title,
            "year": self.year,
            "tmdb_id": self.tmdb_id,
            "size_on_disk": self.size_on_disk,
            "has_file": self.has_file,
            "path": self.path,
            "quality_profile_id": self.quality_profile_id,
            "monitored": self.monitored,
            "episode_file_count": self.episode_file_count,
        }


class _BaseArrClient:
    """Client HTTP strictement lecture seule pour API v3 Radarr / Sonarr."""

    service_name: str = "arr"

    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        timeout: int = 30,
        opener: Callable[..., Any] = urllib.request.urlopen,
    ) -> None:
        if not base_url or not api_key:
            raise ValueError(f"URL et clé API {self.service_name} requises.")
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._timeout = timeout
        self._opener = opener

    def _get_json(self, path: str) -> Any:
        url = f"{self._base_url}{path}"
        req = urllib.request.Request(
            url,
            headers={
                "X-Api-Key": self._api_key,
                "Accept": "application/json",
                "User-Agent": "Replicarr/0.3",
            },
            method="GET",
        )
        try:
            with self._opener(req, timeout=self._timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raise ArrError(f"{self.service_name} HTTP {exc.code} sur GET {path}") from None
        except urllib.error.URLError as exc:
            raise ArrError(f"Erreur {self.service_name} sur GET {path} ({self._base_url}) : {exc.reason}") from None
        except (TimeoutError, json.JSONDecodeError) as exc:
            raise ArrError(f"Erreur {self.service_name} sur GET {path} : {type(exc).__name__}") from None

    def get_system_status(self) -> dict[str, Any]:
        data = self._get_json("/api/v3/system/status")
        return data if isinstance(data, dict) else {}

    def get_quality_profiles(self) -> dict[int, str]:
        data = self._get_json("/api/v3/qualityprofile")
        if not isinstance(data, list):
            return {}
        out: dict[int, str] = {}
        for row in data:
            if isinstance(row, dict) and isinstance(row.get("id"), int):
                out[row["id"]] = str(row.get("name") or f"Profil {row['id']}")
        return out


class RadarrClient(_BaseArrClient):
    """Client Radarr API v3 en lecture seule (aucune suppression ni modification)."""

    service_name = "Radarr"

    def get_movies(self) -> list[ArrMediaItem]:
        rows = self._get_json("/api/v3/movie")
        if not isinstance(rows, list):
            return []
        items: list[ArrMediaItem] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            tmdb_raw = row.get("tmdbId")
            tmdb_id = str(tmdb_raw).strip() if isinstance(tmdb_raw, int) and tmdb_raw > 0 else None
            movie_file = row.get("movieFile") if isinstance(row.get("movieFile"), dict) else {}
            size = int(row.get("sizeOnDisk") or movie_file.get("size") or 0)
            has_file = bool(row.get("hasFile", size > 0))
            items.append(
                ArrMediaItem(
                    source="radarr",
                    media_type="movie",
                    arr_id=int(row.get("id") or 0),
                    title=str(row.get("title") or ""),
                    year=int(row["year"]) if isinstance(row.get("year"), int) else None,
                    tmdb_id=tmdb_id,
                    size_on_disk=max(size, 0),
                    has_file=has_file,
                    path=str(row.get("path") or ""),
                    quality_profile_id=(
                        int(row["qualityProfileId"]) if isinstance(row.get("qualityProfileId"), int) else None
                    ),
                    monitored=bool(row.get("monitored", False)),
                )
            )
        return items


class SonarrClient(_BaseArrClient):
    """Client Sonarr API v3 en lecture seule (aucune suppression ni modification)."""

    service_name = "Sonarr"

    def get_series(self) -> list[ArrMediaItem]:
        rows = self._get_json("/api/v3/series")
        if not isinstance(rows, list):
            return []
        items: list[ArrMediaItem] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            tmdb_raw = row.get("tmdbId")
            tmdb_id = str(tmdb_raw).strip() if isinstance(tmdb_raw, int) and tmdb_raw > 0 else None
            stats = row.get("statistics") if isinstance(row.get("statistics"), dict) else {}
            size = int(stats.get("sizeOnDisk") or row.get("sizeOnDisk") or 0)
            ep_count = int(stats.get("episodeFileCount") or 0)
            items.append(
                ArrMediaItem(
                    source="sonarr",
                    media_type="tv",
                    arr_id=int(row.get("id") or 0),
                    title=str(row.get("title") or ""),
                    year=int(row["year"]) if isinstance(row.get("year"), int) else None,
                    tmdb_id=tmdb_id,
                    size_on_disk=max(size, 0),
                    has_file=ep_count > 0 or size > 0,
                    path=str(row.get("path") or ""),
                    quality_profile_id=(
                        int(row["qualityProfileId"]) if isinstance(row.get("qualityProfileId"), int) else None
                    ),
                    monitored=bool(row.get("monitored", False)),
                    episode_file_count=ep_count,
                )
            )
        return items
