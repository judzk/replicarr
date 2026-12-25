from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable

from replicarr.config import DEFAULT_TMDB_BASE_URL, VALID_OFFER_TYPES, PlatformsConfig
from replicarr.state import CachedAvailability, StateStore

logger = logging.getLogger(__name__)


class TmdbError(RuntimeError):
    """Erreur lors d'un appel à l'API TMDB (sans fuite de clé API)."""


@dataclass(frozen=True)
class ProviderCheckResult:
    """Résultat de la vérification des provider_id configurés face à TMDB."""

    region: str
    matches: tuple[dict[str, Any], ...]
    missing: tuple[dict[str, Any], ...]
    variants: tuple[dict[str, Any], ...]

    @property
    def has_discrepancies(self) -> bool:
        return bool(self.missing or self.variants)


class TmdbClient:
    """Client TMDB v3/v4 avec cache SQLite, limitation de débit et retry 429."""

    def __init__(
        self,
        api_key: str = "",
        read_access_token: str = "",
        *,
        rate_delay: float = 0.25,
        cache_ttl: int = 86400,
        not_found_ttl: int = 604800,
        timeout: int = 30,
        max_retries: int = 3,
        base_url: str = DEFAULT_TMDB_BASE_URL,
        store: StateStore | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        clock_fn: Callable[[], float] = time.time,
        opener: Callable[..., Any] = urllib.request.urlopen,
    ) -> None:
        if not api_key and not read_access_token:
            raise ValueError("TMDB_API_KEY ou TMDB_READ_ACCESS_TOKEN requis.")
        self._api_key = api_key
        self._read_access_token = read_access_token
        self._rate_delay = rate_delay
        self._cache_ttl = cache_ttl
        self._not_found_ttl = not_found_ttl
        self._timeout = timeout
        self._max_retries = max_retries
        self._base_url = base_url.rstrip("/")
        self._store = store
        self._sleep = sleep_fn
        self._clock = clock_fn
        self._opener = opener
        self._last_request_at: float | None = None
        self.api_calls = 0
        self.cache_hits = 0

    def _wait_rate_limit(self) -> None:
        if self._rate_delay <= 0 or self._last_request_at is None:
            return
        elapsed = self._clock() - self._last_request_at
        remaining = self._rate_delay - elapsed
        if remaining > 0:
            self._sleep(remaining)

    def _build_request(self, path: str, params: dict[str, str] | None = None) -> urllib.request.Request:
        query = dict(params or {})
        headers = {
            "Accept": "application/json",
            "User-Agent": "Replicarr/0.3",
        }
        if self._read_access_token:
            headers["Authorization"] = f"Bearer {self._read_access_token}"
        else:
            query["api_key"] = self._api_key
        url = f"{self._base_url}{path}?{urllib.parse.urlencode(query)}"
        return urllib.request.Request(url, headers=headers, method="GET")

    def _get_json(self, path: str, params: dict[str, str] | None = None) -> tuple[int, dict[str, Any]]:
        safe_target = path
        req = self._build_request(path, params)
        attempt = 0
        while True:
            self._wait_rate_limit()
            self._last_request_at = self._clock()
            self.api_calls += 1
            try:
                with self._opener(req, timeout=self._timeout) as resp:
                    status = int(getattr(resp, "status", 200))
                    raw = resp.read().decode("utf-8")
                    return status, json.loads(raw)
            except urllib.error.HTTPError as exc:
                status = int(exc.code)
                if status == 404:
                    return 404, {}
                if status in {429, 500, 502, 503, 504} and attempt < self._max_retries:
                    attempt += 1
                    retry_after = exc.headers.get("Retry-After") if exc.headers else None
                    if retry_after is not None:
                        try:
                            wait = max(float(retry_after), self._rate_delay)
                        except ValueError:
                            wait = float(2**attempt)
                    else:
                        wait = float(2**attempt)
                    logger.warning(
                        "TMDB HTTP %s sur %s, nouvel essai %d/%d dans %.1fs",
                        status,
                        safe_target,
                        attempt,
                        self._max_retries,
                        wait,
                    )
                    self._sleep(wait)
                    continue
                raise TmdbError(f"TMDB HTTP {status} sur {safe_target}") from None
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
                if attempt < self._max_retries:
                    attempt += 1
                    wait = float(2**attempt)
                    logger.warning(
                        "Erreur réseau TMDB sur %s (%s), nouvel essai %d/%d dans %.1fs",
                        safe_target,
                        type(exc).__name__,
                        attempt,
                        self._max_retries,
                        wait,
                    )
                    self._sleep(wait)
                    continue
                raise TmdbError(f"Échec TMDB sur {safe_target} : {type(exc).__name__}") from None

    def test_connection(self) -> dict[str, Any]:
        """Teste la clé API TMDB en lecture seule via /configuration."""
        _, payload = self._get_json("/configuration")
        return {"ok": True, "images_base_url": ((payload.get("images") or {}).get("secure_base_url") or "")}

    def get_availability(
        self,
        media_type: str,
        tmdb_id: str | int,
        region: str = "FR",
        *,
        use_cache: bool = True,
    ) -> CachedAvailability:
        """Retourne toutes les offres TMDB (flatrate, ads, free, rent, buy) pour la région."""
        if media_type not in {"movie", "tv"}:
            raise ValueError(f"media_type invalide: {media_type!r} (attendu: 'movie' ou 'tv')")
        region_up = region.upper()
        tmdb_str = str(tmdb_id).strip()
        if not tmdb_str:
            raise ValueError("tmdb_id vide")

        if use_cache and self._store is not None:
            cached = self._store.get_cached_availability(
                media_type,
                tmdb_str,
                region_up,
                ttl_seconds=self._cache_ttl,
                not_found_ttl_seconds=self._not_found_ttl,
                now=self._clock(),
            )
            if cached is not None:
                self.cache_hits += 1
                return cached

        status, payload = self._get_json(f"/{media_type}/{tmdb_str}/watch/providers")
        offers: dict[str, list[dict[str, object]]] = {offer: [] for offer in sorted(VALID_OFFER_TYPES)}
        link: str | None = None
        if status == 200:
            region_data = (payload.get("results") or {}).get(region_up) or {}
            if isinstance(region_data, dict):
                for offer_key in VALID_OFFER_TYPES:
                    raw_entries = region_data.get(offer_key) or []
                    if isinstance(raw_entries, list):
                        offers[offer_key] = [
                            {
                                "provider_id": entry.get("provider_id"),
                                "provider_name": entry.get("provider_name"),
                            }
                            for entry in raw_entries
                            if isinstance(entry, dict) and isinstance(entry.get("provider_id"), int)
                        ]
                raw_link = region_data.get("link")
                link = str(raw_link) if raw_link else None

        flatrate = offers.get("flatrate", [])
        if self._store is not None:
            return self._store.save_cached_availability(
                media_type,
                tmdb_str,
                region_up,
                flatrate=flatrate,
                link=link,
                status_code=status,
                fetched_at=self._clock(),
                offers=offers,
            )
        return CachedAvailability(
            media_type=media_type,
            tmdb_id=tmdb_str,
            region=region_up,
            flatrate=tuple(flatrate),
            link=link,
            fetched_at=self._clock(),
            status_code=status,
            offers={k: tuple(v) for k, v in offers.items()},
        )

    def get_flatrate_availability(
        self,
        media_type: str,
        tmdb_id: str | int,
        region: str = "FR",
        *,
        use_cache: bool = True,
    ) -> CachedAvailability:
        return self.get_availability(media_type, tmdb_id, region=region, use_cache=use_cache)

    def list_watch_providers(self, media_type: str, region: str = "FR", language: str = "fr-FR") -> list[dict[str, Any]]:
        if media_type not in {"movie", "tv"}:
            raise ValueError(f"media_type invalide: {media_type!r}")
        _, payload = self._get_json(
            f"/watch/providers/{media_type}",
            {"watch_region": region.upper(), "language": language},
        )
        results = payload.get("results") or []
        return [r for r in results if isinstance(r, dict)]


def verify_configured_providers(
    config: PlatformsConfig,
    movie_providers: list[dict[str, Any]],
    tv_providers: list[dict[str, Any]],
) -> ProviderCheckResult:
    """Compare la config locale aux listes réelles TMDB movie/tv et signale écarts et variantes."""
    by_id: dict[int, dict[str, Any]] = {}
    for media_kind, rows in (("movie", movie_providers), ("tv", tv_providers)):
        for row in rows:
            pid = row.get("provider_id")
            if not isinstance(pid, int):
                continue
            entry = by_id.setdefault(
                pid,
                {
                    "provider_id": pid,
                    "provider_name": str(row.get("provider_name", "")),
                    "media_types": [],
                },
            )
            if media_kind not in entry["media_types"]:
                entry["media_types"].append(media_kind)

    configured_ids: set[int] = set()
    matches: list[dict[str, Any]] = []
    missing: list[dict[str, Any]] = []
    for platform in config.platforms:
        for pid in sorted(platform.all_provider_ids):
            configured_ids.add(pid)
            info = by_id.get(pid)
            if info is None:
                missing.append(
                    {
                        "key": platform.key,
                        "configured_name": platform.name,
                        "tag": platform.tag,
                        "provider_id": pid,
                    }
                )
            else:
                matches.append(
                    {
                        "key": platform.key,
                        "configured_name": platform.name,
                        "tag": platform.tag,
                        "provider_id": pid,
                        "tmdb_name": info["provider_name"],
                        "media_types": tuple(info["media_types"]),
                        "name_differs": info["provider_name"].lower() != platform.name.lower(),
                    }
                )

    variants: list[dict[str, Any]] = []
    seen_variants: set[tuple[str, int]] = set()
    for platform in config.platforms:
        keywords = platform.effective_keywords
        for pid, info in sorted(by_id.items()):
            if pid in configured_ids:
                continue
            lname = info["provider_name"].lower()
            if any(kw in lname for kw in keywords):
                pair = (platform.key, pid)
                if pair in seen_variants:
                    continue
                seen_variants.add(pair)
                variants.append(
                    {
                        "related_key": platform.key,
                        "related_tag": platform.tag,
                        "provider_id": pid,
                        "tmdb_name": info["provider_name"],
                        "media_types": tuple(info["media_types"]),
                    }
                )

    return ProviderCheckResult(
        region=config.region,
        matches=tuple(matches),
        missing=tuple(missing),
        variants=tuple(variants),
    )
