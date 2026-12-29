from __future__ import annotations

import copy
import json
import logging
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

logger = logging.getLogger(__name__)


class JellyfinError(RuntimeError):
    """Erreur lors d'un appel à l'API Jellyfin (sans fuite de token)."""


def apply_tags_to_dto(dto: dict[str, Any], new_tags: list[str]) -> dict[str, Any]:
    """Retourne une copie complète du DTO Jellyfin avec uniquement Tags mis à jour."""
    updated = copy.deepcopy(dto)
    deduped: list[str] = []
    seen: set[str] = set()
    for tag in new_tags:
        if not isinstance(tag, str):
            continue
        cleaned = tag.strip()
        if cleaned and cleaned not in seen:
            deduped.append(cleaned)
            seen.add(cleaned)
    updated["Tags"] = deduped
    if "LockedFields" in updated and updated["LockedFields"] is None:
        updated["LockedFields"] = []
    return updated


def save_item_backup(backups_dir: Path, run_id: str, item_dto: dict[str, Any]) -> Path:
    """Sauvegarde l'objet complet Jellyfin d'un item avant modification (sans écrasement)."""
    item_id = str(item_dto.get("Id", "unknown"))
    run_dir = backups_dir / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    target = run_dir / f"{item_id}.json"
    counter = 2
    while target.exists():
        target = run_dir / f"{item_id}_{counter}.json"
        counter += 1
    payload = {
        "saved_at": datetime.now(timezone.utc).isoformat(),
        "run_id": run_id,
        "item": item_dto,
    }
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return target


def load_item_backup(path: Path) -> dict[str, Any]:
    """Charge un fichier de sauvegarde d'item (format wrapper ou DTO brut)."""
    raw = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw, dict) and isinstance(raw.get("item"), dict):
        return raw["item"]
    if isinstance(raw, dict) and "Id" in raw:
        return raw
    raise ValueError(f"Format de sauvegarde invalide : {path}")


class JellyfinClient:
    """Client API Jellyfin strictement non-destructif (aucune suppression de média)."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        user_id: str = "",
        timeout: int = 30,
        page_size: int = 200,
        opener: Callable[..., Any] = urllib.request.urlopen,
    ) -> None:
        if not base_url or not api_key:
            raise ValueError("JELLYFIN_URL et JELLYFIN_API_KEY requis.")
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._user_id = user_id.strip()
        self._timeout = timeout
        self._page_size = page_size
        self._opener = opener

    def _headers(self, has_body: bool = False) -> dict[str, str]:
        safe_token = self._api_key.replace('"', "")
        headers = {
            "Authorization": (
                'MediaBrowser Client="Replicarr", Device="Server", '
                f'DeviceId="replicarr", Version="0.3.5", Token="{safe_token}"'
            ),
            "Accept": "application/json",
            "User-Agent": "Replicarr/0.3.5",
        }
        if has_body:
            headers["Content-Type"] = "application/json"
        return headers

    def _request_json(
        self,
        method: str,
        path: str,
        params: dict[str, str] | None = None,
        body: dict[str, Any] | None = None,
    ) -> Any:
        url = f"{self._base_url}{path}"
        if params:
            url = f"{url}?{urllib.parse.urlencode(params)}"
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers=self._headers(has_body=data is not None), method=method)
        try:
            with self._opener(req, timeout=self._timeout) as resp:
                raw = resp.read().decode("utf-8").strip()
                if not raw:
                    return None
                return json.loads(raw)
        except urllib.error.HTTPError as exc:
            raise JellyfinError(f"Jellyfin HTTP {exc.code} sur {method} {path}") from None
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            raise JellyfinError(f"Erreur Jellyfin sur {method} {path} : {type(exc).__name__}") from None

    def get_public_info(self) -> dict[str, Any]:
        result = self._request_json("GET", "/System/Info/Public")
        return result if isinstance(result, dict) else {}

    def get_system_info(self) -> dict[str, Any]:
        result = self._request_json("GET", "/System/Info")
        return result if isinstance(result, dict) else {}

    def get_item_counts(self) -> dict[str, int]:
        """Retourne le nombre de films / séries / épisodes via GET /Items/Counts."""
        result = self._request_json("GET", "/Items/Counts")
        if not isinstance(result, dict):
            return {"movies": 0, "series": 0, "episodes": 0}
        return {
            "movies": int(result.get("MovieCount") or 0),
            "series": int(result.get("SeriesCount") or 0),
            "episodes": int(result.get("EpisodeCount") or 0),
        }

    def resolve_user_id(self) -> str:
        if self._user_id:
            return self._user_id
        users = self._request_json("GET", "/Users")
        if not isinstance(users, list) or not users:
            raise JellyfinError("Impossible de résoudre un USER_ID Jellyfin via GET /Users.")
        admin = next(
            (u for u in users if isinstance(u, dict) and (u.get("Policy") or {}).get("IsAdministrator")),
            None,
        )
        chosen = admin or users[0]
        uid = str(chosen.get("Id", "")).strip()
        if not uid:
            raise JellyfinError("USER_ID vide retourné par Jellyfin.")
        self._user_id = uid
        return uid

    def get_libraries(self) -> list[dict[str, str]]:
        payload = self._request_json("GET", "/Library/VirtualFolders")
        if not isinstance(payload, list):
            return []
        libs: list[dict[str, str]] = []
        for entry in payload:
            if not isinstance(entry, dict):
                continue
            lib_id = str(entry.get("ItemId") or entry.get("Id") or "").strip()
            name = str(entry.get("Name") or "").strip()
            if lib_id and name:
                libs.append({"id": lib_id, "name": name, "type": str(entry.get("CollectionType") or "")})
        return libs

    def iter_media_items(
        self,
        item_types: tuple[str, ...] = ("Movie", "Series"),
        *,
        limit: int | None = None,
        parent_id: str | None = None,
    ) -> Iterator[dict[str, Any]]:
        start_index = 0
        yielded = 0
        include_types = ",".join(item_types)
        while True:
            batch_limit = self._page_size
            if limit is not None:
                remaining = limit - yielded
                if remaining <= 0:
                    return
                batch_limit = min(batch_limit, remaining)
            params = {
                "IncludeItemTypes": include_types,
                "Recursive": "true",
                "Fields": "ProviderIds,Tags,LockedFields,LockData",
                "StartIndex": str(start_index),
                "Limit": str(batch_limit),
                "SortBy": "SortName",
                "SortOrder": "Ascending",
            }
            if parent_id:
                params["ParentId"] = parent_id
            payload = self._request_json("GET", "/Items", params=params)
            items = (payload or {}).get("Items") or [] if isinstance(payload, dict) else []
            if not items:
                return
            for item in items:
                if isinstance(item, dict):
                    yield item
                    yielded += 1
                    if limit is not None and yielded >= limit:
                        return
            total = int((payload or {}).get("TotalRecordCount") or 0) if isinstance(payload, dict) else 0
            start_index += len(items)
            if total and start_index >= total:
                return

    def get_item_full(self, item_id: str) -> dict[str, Any]:
        user_id = self.resolve_user_id()
        result = self._request_json("GET", f"/Users/{user_id}/Items/{item_id}")
        if not isinstance(result, dict):
            raise JellyfinError(f"Réponse invalide pour l'item {item_id}")
        return result

    def update_item(self, item_id: str, full_dto: dict[str, Any]) -> None:
        self._request_json("POST", f"/Items/{item_id}", body=full_dto)
