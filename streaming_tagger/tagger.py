from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from streaming_tagger import JUSTWATCH_ATTRIBUTION
from streaming_tagger.config import PlatformsConfig
from streaming_tagger.jellyfin import (
    JellyfinClient,
    JellyfinError,
    apply_tags_to_dto,
    load_item_backup,
    save_item_backup,
)
from streaming_tagger.state import StateStore
from streaming_tagger.tmdb import TmdbClient, TmdbError

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class TagPlan:
    """Plan de mise à jour des tags pour un seul item Jellyfin."""

    current_tags: tuple[str, ...]
    new_tags: tuple[str, ...]
    to_add: tuple[str, ...]
    to_remove: tuple[str, ...]
    stale_owned_to_prune: tuple[str, ...]
    preexisting_matched: tuple[str, ...]
    preexisting_unverified: tuple[str, ...]
    desired_provider_ids: dict[str, int] = field(default_factory=dict)

    @property
    def needs_jellyfin_update(self) -> bool:
        return bool(self.to_add or self.to_remove)


@dataclass
class SyncAction:
    item_id: str
    item_name: str
    item_type: str
    tmdb_id: str | None
    status: str
    added: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()
    preexisting_matched: tuple[str, ...] = ()
    preexisting_unverified: tuple[str, ...] = ()
    backup_path: str | None = None
    reason: str | None = None


@dataclass
class SyncReport:
    run_id: str
    region: str
    dry_run: bool
    attribution: str
    offer_types: tuple[str, ...] = ("flatrate",)
    total_scanned: int = 0
    unchanged: int = 0
    updated: int = 0
    would_update: int = 0
    skipped_no_tmdb: int = 0
    skipped_locked: int = 0
    skipped_type: int = 0
    errors: int = 0
    preexisting_matched_total: int = 0
    preexisting_unverified_total: int = 0
    tmdb_api_calls: int = 0
    tmdb_cache_hits: int = 0
    actions: list[SyncAction] = field(default_factory=list)


def extract_tmdb_id(item: dict[str, Any]) -> str | None:
    """Extrait ProviderIds.Tmdb de façon insensible à la casse."""
    provider_ids = item.get("ProviderIds")
    if not isinstance(provider_ids, dict):
        return None
    for key, value in provider_ids.items():
        if str(key).lower() == "tmdb" and value is not None:
            cleaned = str(value).strip()
            if cleaned:
                return cleaned
    return None


def map_jellyfin_type_to_tmdb(item_type: str | None) -> str | None:
    if item_type == "Movie":
        return "movie"
    if item_type == "Series":
        return "tv"
    return None


def get_tags_lock_reason(item: dict[str, Any]) -> str | None:
    """Retourne la raison si le verrouillage Jellyfin protège les tags de l'item."""
    if item.get("LockData") is True:
        return "LockData=True"
    locked_fields = item.get("LockedFields")
    if isinstance(locked_fields, list):
        for field_name in locked_fields:
            if isinstance(field_name, str) and field_name.strip().lower() == "tags":
                return "LockedFields contient 'Tags'"
    return None


def compute_desired_tags(
    flatrate_provider_ids: frozenset[int],
    config: PlatformsConfig,
) -> dict[str, int]:
    """Associe chaque tag géré souhaité à un provider_id TMDB détecté."""
    desired: dict[str, int] = {}
    for platform in config.enabled_platforms:
        matching_ids = sorted(flatrate_provider_ids & platform.all_provider_ids)
        if matching_ids:
            desired[platform.tag] = matching_ids[0]
    return desired


def compute_tag_plan(
    current_tags: list[str] | tuple[str, ...] | None,
    desired_tags: dict[str, int],
    owned_tags: set[str],
    managed_tags: frozenset[str],
) -> TagPlan:
    """Calcule de façon pure et idempotente les tags à ajouter, retirer ou signaler.

    Règle stricte de propriété : comme les tags n'ont pas de préfixe dédié, le script
    ne retire un tag que s'il l'a lui-même posé (présent dans owned_tags).
    """
    raw_current = [t for t in (current_tags or []) if isinstance(t, str) and t.strip()]
    current_set = set(raw_current)

    to_add = tuple(sorted(tag for tag in desired_tags if tag not in current_set))
    to_remove = tuple(
        sorted(
            tag
            for tag in current_set
            if tag in managed_tags and tag not in desired_tags and tag in owned_tags
        )
    )
    stale_owned_to_prune = tuple(
        sorted(
            tag
            for tag in owned_tags
            if tag in managed_tags and tag not in desired_tags and tag not in current_set
        )
    )
    preexisting_matched = tuple(
        sorted(tag for tag in current_set if tag in desired_tags and tag not in owned_tags)
    )
    preexisting_unverified = tuple(
        sorted(
            tag
            for tag in current_set
            if tag in managed_tags and tag not in desired_tags and tag not in owned_tags
        )
    )

    remove_set = set(to_remove)
    new_tags_list = [tag for tag in raw_current if tag not in remove_set]
    new_tags_list.extend(to_add)

    return TagPlan(
        current_tags=tuple(raw_current),
        new_tags=tuple(new_tags_list),
        to_add=to_add,
        to_remove=to_remove,
        stale_owned_to_prune=stale_owned_to_prune,
        preexisting_matched=preexisting_matched,
        preexisting_unverified=preexisting_unverified,
        desired_provider_ids=dict(desired_tags),
    )


def _resolve_target_library_ids(
    jellyfin: JellyfinClient,
    include_libraries: tuple[str, ...],
    exclude_libraries: tuple[str, ...],
) -> list[str] | None:
    """Résout les ParentId Jellyfin selon include_libraries / exclude_libraries."""
    if not include_libraries and not exclude_libraries:
        return None
    libraries = jellyfin.get_libraries()
    by_id = {lib["id"].lower(): lib for lib in libraries}
    by_name = {lib["name"].lower(): lib for lib in libraries}

    def match_lib(token: str) -> dict[str, str] | None:
        low = token.strip().lower()
        return by_id.get(low) or by_name.get(low)

    if include_libraries:
        selected: list[dict[str, str]] = []
        missing: list[str] = []
        for token in include_libraries:
            found = match_lib(token)
            if found is None:
                missing.append(token)
            elif found not in selected:
                selected.append(found)
        if missing:
            available = [lib["name"] for lib in libraries]
            raise JellyfinError(
                f"Bibliothèque(s) introuvable(s) : {missing}. Disponibles : {available}"
            )
    else:
        selected = list(libraries)

    if exclude_libraries:
        excluded_ids: set[str] = set()
        for token in exclude_libraries:
            found = match_lib(token)
            if found is not None:
                excluded_ids.add(found["id"])
        selected = [lib for lib in selected if lib["id"] not in excluded_ids]

    return [lib["id"] for lib in selected]


def _iter_target_items(
    jellyfin: JellyfinClient,
    *,
    item_id: str | None,
    item_types: tuple[str, ...],
    limit: int | None,
    include_libraries: tuple[str, ...],
    exclude_libraries: tuple[str, ...],
) -> Any:
    if item_id:
        return [jellyfin.get_item_full(item_id)]
    library_ids = _resolve_target_library_ids(jellyfin, include_libraries, exclude_libraries)
    if library_ids is None:
        return jellyfin.iter_media_items(item_types=item_types, limit=limit)

    def gen() -> Any:
        seen: set[str] = set()
        yielded = 0
        for lib_id in library_ids:
            remaining = None if limit is None else max(limit - yielded, 0)
            if remaining == 0:
                return
            for item in jellyfin.iter_media_items(item_types=item_types, limit=remaining, parent_id=lib_id):
                iid = str(item.get("Id", ""))
                if iid and iid in seen:
                    continue
                if iid:
                    seen.add(iid)
                yield item
                yielded += 1
                if limit is not None and yielded >= limit:
                    return

    return gen()


def run_sync(
    *,
    jellyfin: JellyfinClient,
    tmdb: TmdbClient,
    store: StateStore,
    config: PlatformsConfig,
    backups_dir: Path,
    apply: bool = False,
    limit: int | None = None,
    item_id: str | None = None,
    item_types: tuple[str, ...] = ("Movie", "Series"),
    use_cache: bool = True,
) -> SyncReport:
    """Exécute la synchronisation des tags (simulation par défaut si apply=False)."""
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ")
    report = SyncReport(
        run_id=run_id,
        region=config.region,
        dry_run=not apply,
        attribution=config.attribution or JUSTWATCH_ATTRIBUTION,
        offer_types=config.offer_types,
    )
    managed_tags = config.managed_tags

    items_iter = _iter_target_items(
        jellyfin,
        item_id=item_id,
        item_types=item_types,
        limit=limit,
        include_libraries=config.include_libraries,
        exclude_libraries=config.exclude_libraries,
    )

    for item in items_iter:
        report.total_scanned += 1
        cur_id = str(item.get("Id", "")).strip()
        cur_name = str(item.get("Name", cur_id))
        cur_type = str(item.get("Type", ""))
        tmdb_type = map_jellyfin_type_to_tmdb(cur_type)
        if tmdb_type is None:
            report.skipped_type += 1
            report.actions.append(
                SyncAction(cur_id, cur_name, cur_type, None, "skipped_type", reason=f"Type ignoré: {cur_type}")
            )
            continue

        tmdb_id = extract_tmdb_id(item)
        if not tmdb_id:
            report.skipped_no_tmdb += 1
            logger.info("Ignoré (sans TmdbId) : %s (%s)", cur_name, cur_type)
            report.actions.append(
                SyncAction(cur_id, cur_name, cur_type, None, "skipped_no_tmdb", reason="ProviderIds.Tmdb absent")
            )
            continue

        try:
            availability = tmdb.get_availability(
                tmdb_type,
                tmdb_id,
                region=config.region,
                use_cache=use_cache,
            )
        except TmdbError as exc:
            report.errors += 1
            logger.error("Erreur TMDB pour %s (tmdb=%s) : %s", cur_name, tmdb_id, exc)
            report.actions.append(SyncAction(cur_id, cur_name, cur_type, tmdb_id, "error", reason=str(exc)))
            continue

        desired = compute_desired_tags(availability.provider_ids_for(config.offer_types), config)
        owned = store.get_owned_tags(cur_id)
        plan = compute_tag_plan(item.get("Tags"), desired, owned, managed_tags)

        if plan.preexisting_matched:
            report.preexisting_matched_total += len(plan.preexisting_matched)
            logger.info(
                "Tag(s) préexistant(s) concordant(s) non géré(s) par le script (conservés) sur %s : %s",
                cur_name,
                ", ".join(plan.preexisting_matched),
            )
        if plan.preexisting_unverified:
            report.preexisting_unverified_total += len(plan.preexisting_unverified)
            logger.warning(
                "Tag(s) préexistant(s) NON retiré(s) sur %s (absents de TMDB %s %s mais non posés par ce script) : %s",
                cur_name,
                config.region,
                "+".join(config.offer_types),
                ", ".join(plan.preexisting_unverified),
            )

        # Nettoyage de l'état local si un tag que le script avait posé n'est déjà plus dans Jellyfin
        if apply and plan.stale_owned_to_prune:
            for stale in plan.stale_owned_to_prune:
                store.remove_applied_tag(cur_id, stale)

        if not plan.needs_jellyfin_update:
            report.unchanged += 1
            report.actions.append(
                SyncAction(
                    cur_id,
                    cur_name,
                    cur_type,
                    tmdb_id,
                    "unchanged",
                    preexisting_matched=plan.preexisting_matched,
                    preexisting_unverified=plan.preexisting_unverified,
                )
            )
            continue

        lock_reason = get_tags_lock_reason(item)
        if lock_reason:
            report.skipped_locked += 1
            logger.warning("Ignoré (verrouillé : %s) : %s", lock_reason, cur_name)
            report.actions.append(
                SyncAction(
                    cur_id,
                    cur_name,
                    cur_type,
                    tmdb_id,
                    "skipped_locked",
                    added=plan.to_add,
                    removed=plan.to_remove,
                    preexisting_matched=plan.preexisting_matched,
                    preexisting_unverified=plan.preexisting_unverified,
                    reason=lock_reason,
                )
            )
            continue

        if not apply:
            report.would_update += 1
            logger.info(
                "[SIMULATION] %s (%s) : +%s -%s",
                cur_name,
                cur_type,
                list(plan.to_add),
                list(plan.to_remove),
            )
            report.actions.append(
                SyncAction(
                    cur_id,
                    cur_name,
                    cur_type,
                    tmdb_id,
                    "would_update",
                    added=plan.to_add,
                    removed=plan.to_remove,
                    preexisting_matched=plan.preexisting_matched,
                    preexisting_unverified=plan.preexisting_unverified,
                )
            )
            continue

        # Application réelle : GET complet -> re-vérif verrou -> backup -> POST DTO complet
        try:
            full_dto = jellyfin.get_item_full(cur_id)
            full_lock_reason = get_tags_lock_reason(full_dto)
            if full_lock_reason:
                report.skipped_locked += 1
                logger.warning("Ignoré après lecture complète (verrouillé : %s) : %s", full_lock_reason, cur_name)
                report.actions.append(
                    SyncAction(
                        cur_id,
                        cur_name,
                        cur_type,
                        tmdb_id,
                        "skipped_locked",
                        added=plan.to_add,
                        removed=plan.to_remove,
                        reason=full_lock_reason,
                    )
                )
                continue

            # Recalcul sur l'objet complet le plus frais
            fresh_plan = compute_tag_plan(full_dto.get("Tags"), desired, owned, managed_tags)
            if not fresh_plan.needs_jellyfin_update:
                report.unchanged += 1
                report.actions.append(
                    SyncAction(cur_id, cur_name, cur_type, tmdb_id, "unchanged")
                )
                continue

            backup_file = save_item_backup(backups_dir, run_id, full_dto)
            updated_dto = apply_tags_to_dto(full_dto, list(fresh_plan.new_tags))
            jellyfin.update_item(cur_id, updated_dto)

            for tag in fresh_plan.to_add:
                store.record_applied_tag(cur_id, tag, provider_id=fresh_plan.desired_provider_ids.get(tag))
            for tag in fresh_plan.to_remove:
                store.remove_applied_tag(cur_id, tag)

            report.updated += 1
            logger.info(
                "[APPLIQUÉ] %s (%s) : +%s -%s (backup: %s)",
                cur_name,
                cur_type,
                list(fresh_plan.to_add),
                list(fresh_plan.to_remove),
                backup_file,
            )
            report.actions.append(
                SyncAction(
                    cur_id,
                    cur_name,
                    cur_type,
                    tmdb_id,
                    "updated",
                    added=fresh_plan.to_add,
                    removed=fresh_plan.to_remove,
                    preexisting_matched=fresh_plan.preexisting_matched,
                    preexisting_unverified=fresh_plan.preexisting_unverified,
                    backup_path=str(backup_file),
                )
            )
        except JellyfinError as exc:
            report.errors += 1
            logger.error("Erreur Jellyfin pour %s (%s) : %s", cur_name, cur_id, exc)
            report.actions.append(SyncAction(cur_id, cur_name, cur_type, tmdb_id, "error", reason=str(exc)))

    report.tmdb_api_calls = tmdb.api_calls
    report.tmdb_cache_hits = tmdb.cache_hits
    return report


def run_restore(
    *,
    jellyfin: JellyfinClient,
    store: StateStore,
    backup_path: Path,
    managed_tags: frozenset[str],
    apply: bool = False,
) -> dict[str, Any]:
    """Restaure uniquement le champ Tags d'un item à partir d'une sauvegarde JSON."""
    saved_dto = load_item_backup(backup_path)
    item_id = str(saved_dto.get("Id", "")).strip()
    if not item_id:
        raise ValueError("La sauvegarde ne contient pas d'Id Jellyfin.")
    saved_tags = [t for t in (saved_dto.get("Tags") or []) if isinstance(t, str)]

    current_dto = jellyfin.get_item_full(item_id)
    current_tags = [t for t in (current_dto.get("Tags") or []) if isinstance(t, str)]
    lock_reason = get_tags_lock_reason(current_dto)
    if lock_reason:
        return {
            "item_id": item_id,
            "name": current_dto.get("Name", item_id),
            "status": "skipped_locked",
            "reason": lock_reason,
            "current_tags": current_tags,
            "target_tags": saved_tags,
        }

    if apply:
        updated_dto = apply_tags_to_dto(current_dto, saved_tags)
        jellyfin.update_item(item_id, updated_dto)
        # Synchronise l'état de propriété : retire du registre les tags gérés absents de la sauvegarde
        saved_set = set(saved_tags)
        for tag in store.get_owned_tags(item_id):
            if tag in managed_tags and tag not in saved_set:
                store.remove_applied_tag(item_id, tag)
        status = "restored"
    else:
        status = "would_restore"

    return {
        "item_id": item_id,
        "name": current_dto.get("Name", item_id),
        "status": status,
        "current_tags": current_tags,
        "target_tags": saved_tags,
    }
