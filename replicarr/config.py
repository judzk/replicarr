from __future__ import annotations

import json
import os
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Mapping, Sequence

VALID_OFFER_TYPES: frozenset[str] = frozenset({"flatrate", "ads", "free", "rent", "buy"})
DEFAULT_TMDB_BASE_URL = "https://api.themoviedb.org/3"
DEFAULT_WEB_HOST = "127.0.0.1"
DEFAULT_WEB_PORT = 8787


@dataclass(frozen=True)
class Platform:
    """Définition d'une plateforme de streaming configurée."""

    key: str
    name: str
    tag: str
    provider_id: int
    extra_provider_ids: tuple[int, ...] = ()
    match_keywords: tuple[str, ...] = ()
    enabled: bool = True
    notes: str = ""

    @property
    def all_provider_ids(self) -> frozenset[int]:
        return frozenset({self.provider_id, *self.extra_provider_ids})

    @property
    def effective_keywords(self) -> tuple[str, ...]:
        if self.match_keywords:
            return tuple(k.lower() for k in self.match_keywords if k.strip())
        return (self.name.lower(),)

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "name": self.name,
            "tag": self.tag,
            "provider_id": self.provider_id,
            "extra_provider_ids": list(self.extra_provider_ids),
            "match_keywords": list(self.match_keywords),
            "enabled": self.enabled,
            "notes": self.notes,
        }


@dataclass(frozen=True)
class PlatformsConfig:
    """Configuration modulaire des plateformes, de la région et des règles de tagging."""

    region: str
    attribution: str
    platforms: tuple[Platform, ...]
    language: str = "fr-FR"
    offer_types: tuple[str, ...] = ("flatrate",)
    tag_prefix: str = ""
    tag_template: str = "{name} {region}"
    include_libraries: tuple[str, ...] = ()
    exclude_libraries: tuple[str, ...] = ()

    @property
    def enabled_platforms(self) -> tuple[Platform, ...]:
        return tuple(p for p in self.platforms if p.enabled)

    @property
    def managed_tags(self) -> frozenset[str]:
        return frozenset(p.tag for p in self.enabled_platforms)

    def tag_to_platform(self) -> dict[str, Platform]:
        return {p.tag: p for p in self.enabled_platforms}

    def provider_id_to_platforms(self) -> dict[int, list[Platform]]:
        mapping: dict[int, list[Platform]] = {}
        for platform in self.enabled_platforms:
            for pid in platform.all_provider_ids:
                mapping.setdefault(pid, []).append(platform)
        return mapping

    def to_dict(self) -> dict[str, Any]:
        return {
            "region": self.region,
            "language": self.language,
            "offer_types": list(self.offer_types),
            "tag_prefix": self.tag_prefix,
            "tag_template": self.tag_template,
            "include_libraries": list(self.include_libraries),
            "exclude_libraries": list(self.exclude_libraries),
            "attribution": self.attribution,
            "platforms": [p.to_dict() for p in self.platforms],
        }


@dataclass(frozen=True)
class NotificationChannelConfig:
    """Paramètres d'un canal de notification (ntfy, Discord, Gotify, Telegram, Webhook)."""

    enabled: bool = False
    url: str = ""
    token: str = ""
    topic: str = ""
    chat_id: str = ""
    priority: str = "default"
    headers: Mapping[str, str] = field(default_factory=dict)

    def to_dict(self, *, mask_secrets: bool = False) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "url": self.url,
            "token": mask_secret(self.token) if mask_secrets else self.token,
            "has_token": bool(self.token),
            "topic": self.topic,
            "chat_id": self.chat_id,
            "priority": self.priority,
            "headers": dict(self.headers),
        }


@dataclass(frozen=True)
class NotificationsConfig:
    """Stack de notifications multi-canaux."""

    on_sync_complete: bool = True
    on_changes_only: bool = False
    on_duplicates_found: bool = True
    on_error: bool = True
    ntfy: NotificationChannelConfig = field(default_factory=NotificationChannelConfig)
    discord: NotificationChannelConfig = field(default_factory=NotificationChannelConfig)
    gotify: NotificationChannelConfig = field(default_factory=NotificationChannelConfig)
    telegram: NotificationChannelConfig = field(default_factory=NotificationChannelConfig)
    webhook: NotificationChannelConfig = field(default_factory=NotificationChannelConfig)

    def channel(self, name: str) -> NotificationChannelConfig:
        mapping = {
            "ntfy": self.ntfy,
            "discord": self.discord,
            "gotify": self.gotify,
            "telegram": self.telegram,
            "webhook": self.webhook,
        }
        if name not in mapping:
            raise ValueError(f"Canal de notification inconnu: {name!r}")
        return mapping[name]

    def to_dict(self, *, mask_secrets: bool = False) -> dict[str, Any]:
        return {
            "on_sync_complete": self.on_sync_complete,
            "on_changes_only": self.on_changes_only,
            "on_duplicates_found": self.on_duplicates_found,
            "on_error": self.on_error,
            "ntfy": self.ntfy.to_dict(mask_secrets=mask_secrets),
            "discord": self.discord.to_dict(mask_secrets=mask_secrets),
            "gotify": self.gotify.to_dict(mask_secrets=mask_secrets),
            "telegram": self.telegram.to_dict(mask_secrets=mask_secrets),
            "webhook": self.webhook.to_dict(mask_secrets=mask_secrets),
        }


@dataclass(frozen=True)
class ScheduleConfig:
    """Configuration du planificateur interne (cron 5 champs, désactivé par défaut)."""

    enabled: bool = False
    cron: str = "0 4 * * *"
    apply: bool = False
    notify: bool = True
    refresh_duplicates: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "cron": self.cron,
            "apply": self.apply,
            "notify": self.notify,
            "refresh_duplicates": self.refresh_duplicates,
        }


@dataclass(frozen=True)
class Settings:
    """Paramètres d'exécution fusionnés (env > .env > data/settings.json > défauts)."""

    tmdb_api_key: str
    tmdb_read_access_token: str
    jellyfin_url: str
    jellyfin_api_key: str
    jellyfin_user_id: str
    radarr_url: str = ""
    radarr_api_key: str = ""
    sonarr_url: str = ""
    sonarr_api_key: str = ""
    config_path: Path = Path("config/platforms.json")
    data_dir: Path = Path("data")
    log_file: Path = Path("data/replicarr.log")
    tmdb_base_url: str = DEFAULT_TMDB_BASE_URL
    tmdb_rate_delay: float = 0.25
    tmdb_cache_ttl: int = 86400
    tmdb_not_found_ttl: int = 604800
    http_timeout: int = 30
    max_retries: int = 3
    region_override: str = ""
    language_override: str = ""
    offer_types_override: tuple[str, ...] = ()
    tag_prefix_override: str | None = None
    include_libraries_override: tuple[str, ...] = ()
    exclude_libraries_override: tuple[str, ...] = ()
    web_host: str = DEFAULT_WEB_HOST
    web_port: int = DEFAULT_WEB_PORT
    web_base_path: str = ""
    web_username: str = "admin"
    web_password: str = ""
    schedule: ScheduleConfig = field(default_factory=ScheduleConfig)
    notifications: NotificationsConfig = field(default_factory=NotificationsConfig)
    extra: Mapping[str, str] = field(default_factory=dict)

    @property
    def has_tmdb_credentials(self) -> bool:
        return bool(self.tmdb_api_key or self.tmdb_read_access_token)

    @property
    def has_jellyfin_credentials(self) -> bool:
        return bool(self.jellyfin_url and self.jellyfin_api_key)

    @property
    def has_radarr_credentials(self) -> bool:
        return bool(self.radarr_url and self.radarr_api_key)

    @property
    def has_sonarr_credentials(self) -> bool:
        return bool(self.sonarr_url and self.sonarr_api_key)

    @property
    def state_db_path(self) -> Path:
        return self.data_dir / "state.sqlite3"

    @property
    def backups_dir(self) -> Path:
        return self.data_dir / "backups"

    @property
    def settings_json_path(self) -> Path:
        return self.data_dir / "settings.json"

    def to_public_dict(self) -> dict[str, Any]:
        """Sérialise les paramètres pour l'API web en masquant strictement tous les secrets."""
        env_locked = {
            "tmdb_api_key": bool(os.environ.get("TMDB_API_KEY", "").strip()),
            "tmdb_read_access_token": bool(os.environ.get("TMDB_READ_ACCESS_TOKEN", "").strip()),
            "tmdb_base_url": bool(os.environ.get("TMDB_BASE_URL", "").strip()),
            "jellyfin_url": bool(os.environ.get("JELLYFIN_URL", "").strip()),
            "jellyfin_api_key": bool(os.environ.get("JELLYFIN_API_KEY", "").strip()),
            "radarr_url": bool(os.environ.get("RADARR_URL", "").strip()),
            "radarr_api_key": bool(os.environ.get("RADARR_API_KEY", "").strip()),
            "sonarr_url": bool(os.environ.get("SONARR_URL", "").strip()),
            "sonarr_api_key": bool(os.environ.get("SONARR_API_KEY", "").strip()),
        }
        return {
            "tmdb": {
                "base_url": self.tmdb_base_url,
                "has_api_key": bool(self.tmdb_api_key),
                "api_key_masked": mask_secret(self.tmdb_api_key),
                "has_read_access_token": bool(self.tmdb_read_access_token),
                "read_access_token_masked": mask_secret(self.tmdb_read_access_token),
                "rate_delay": self.tmdb_rate_delay,
                "cache_ttl": self.tmdb_cache_ttl,
                "not_found_ttl": self.tmdb_not_found_ttl,
                "locked_api_key": env_locked["tmdb_api_key"],
                "locked_read_access_token": env_locked["tmdb_read_access_token"],
                "locked_base_url": env_locked["tmdb_base_url"],
            },
            "jellyfin": {
                "url": self.jellyfin_url,
                "has_api_key": bool(self.jellyfin_api_key),
                "api_key_masked": mask_secret(self.jellyfin_api_key),
                "user_id": self.jellyfin_user_id,
                "locked_url": env_locked["jellyfin_url"],
                "locked_api_key": env_locked["jellyfin_api_key"],
            },
            "radarr": {
                "url": self.radarr_url,
                "has_api_key": bool(self.radarr_api_key),
                "api_key_masked": mask_secret(self.radarr_api_key),
                "locked_url": env_locked["radarr_url"],
                "locked_api_key": env_locked["radarr_api_key"],
            },
            "sonarr": {
                "url": self.sonarr_url,
                "has_api_key": bool(self.sonarr_api_key),
                "api_key_masked": mask_secret(self.sonarr_api_key),
                "locked_url": env_locked["sonarr_url"],
                "locked_api_key": env_locked["sonarr_api_key"],
            },
            "web": {
                "host": self.web_host,
                "port": self.web_port,
                "base_path": self.web_base_path,
                "username": self.web_username,
                "auth_enabled": bool(self.web_password),
            },
            "schedule": self.schedule.to_dict(),
            "notifications": self.notifications.to_dict(mask_secrets=True),
            "config_path": str(self.config_path),
            "data_dir": str(self.data_dir),
            "log_file": str(self.log_file),
        }


def normalize_base_path(raw: str | None) -> str:
    """Normalise un sous-chemin HTTP (ex: 'replicarr/' -> '/replicarr', '/' -> '')."""
    if not raw:
        return ""
    cleaned = raw.strip().strip("/")
    if not cleaned:
        return ""
    return f"/{cleaned}"


def mask_secret(value: str) -> str:
    """Masque un secret pour l'affichage (n'expose jamais la valeur complète)."""
    cleaned = value.strip()
    if not cleaned:
        return ""
    if len(cleaned) <= 6:
        return "••••••"
    return f"••••••{cleaned[-4:]}"


def parse_csv_list(raw: str | Sequence[str] | None) -> tuple[str, ...]:
    """Convertit une chaîne séparée par virgules ou une séquence en tuple nettoyé."""
    if raw is None:
        return ()
    parts = raw.split(",") if isinstance(raw, str) else list(raw)
    result: list[str] = []
    seen: set[str] = set()
    for part in parts:
        cleaned = str(part).strip()
        if cleaned and cleaned not in seen:
            result.append(cleaned)
            seen.add(cleaned)
    return tuple(result)


def validate_region(region: str) -> str:
    cleaned = region.strip().upper()
    if len(cleaned) != 2 or not cleaned.isalpha():
        raise ValueError(f"Code région invalide: {region!r} (attendu: ISO-3166-1 alpha-2, ex: FR, US)")
    return cleaned


def validate_offer_types(offer_types: Sequence[str]) -> tuple[str, ...]:
    cleaned = tuple(dict.fromkeys(str(o).strip().lower() for o in offer_types if str(o).strip()))
    if not cleaned:
        raise ValueError("offer_types doit contenir au moins une valeur parmi: flatrate, ads, free, rent, buy.")
    invalid = [o for o in cleaned if o not in VALID_OFFER_TYPES]
    if invalid:
        raise ValueError(
            f"Type(s) d'offre invalide(s): {invalid}. Valeurs autorisées: {sorted(VALID_OFFER_TYPES)}"
        )
    return cleaned


def _format_platform_tag(
    *,
    explicit_tag: str,
    name: str,
    key: str,
    region: str,
    tag_template: str,
    tag_prefix: str,
) -> str:
    base = explicit_tag.strip() if explicit_tag.strip() else tag_template.format(name=name, region=region, key=key)
    base = base.strip()
    if not base:
        raise ValueError(f"Tag vide généré pour la plateforme {key!r}.")
    if tag_prefix and not base.startswith(tag_prefix):
        return f"{tag_prefix}{base}"
    return base


def load_env_file(path: Path) -> dict[str, str]:
    """Charge un fichier .env simple (KEY=VALUE) sans exécuter de shell."""
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if not key:
            continue
        if len(val) >= 2 and val[0] == val[-1] and val[0] in {"'", '"'}:
            val = val[1:-1]
        values[key] = val
    return values


def _parse_float(value: Any, default: float, name: str) -> float:
    if value is None or value == "":
        return default
    cleaned = str(value).strip().replace(",", ".")
    parsed = float(cleaned)
    if parsed < 0:
        raise ValueError(f"{name} doit être >= 0 (reçu: {parsed})")
    return parsed


def _parse_int(value: Any, default: int, name: str) -> int:
    if value is None or value == "":
        return default
    cleaned = str(value).strip().replace(" ", "")
    parsed = int(float(cleaned)) if "." in cleaned or "," in cleaned else int(cleaned)
    if parsed < 0:
        raise ValueError(f"{name} doit être >= 0 (reçu: {parsed})")
    return parsed


def _load_json_dict(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"{path} doit contenir un objet JSON.")
    return raw


def save_settings_json(path: Path, data: dict[str, Any]) -> None:
    """Enregistre data/settings.json avec permissions strictes 0600."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    tmp.replace(path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _parse_channel(raw: Any, defaults: NotificationChannelConfig) -> NotificationChannelConfig:
    if not isinstance(raw, dict):
        return defaults
    headers = raw.get("headers") if isinstance(raw.get("headers"), dict) else {}
    return NotificationChannelConfig(
        enabled=bool(raw.get("enabled", defaults.enabled)),
        url=str(raw.get("url", defaults.url)).strip().rstrip("/"),
        token=str(raw.get("token", defaults.token)).strip(),
        topic=str(raw.get("topic", defaults.topic)).strip(),
        chat_id=str(raw.get("chat_id", defaults.chat_id)).strip(),
        priority=str(raw.get("priority", defaults.priority)).strip() or "default",
        headers={str(k): str(v) for k, v in headers.items() if str(k).strip()},
    )


def _load_notifications_from_sources(
    file_settings: dict[str, Any],
    get_env: Any,
) -> NotificationsConfig:
    raw_notif = file_settings.get("notifications") if isinstance(file_settings.get("notifications"), dict) else {}
    ntfy = _parse_channel(
        raw_notif.get("ntfy"),
        NotificationChannelConfig(
            enabled=bool(get_env("NTFY_URL")),
            url=get_env("NTFY_URL").rstrip("/"),
            topic=get_env("NTFY_TOPIC"),
            token=get_env("NTFY_TOKEN"),
            priority=get_env("NTFY_PRIORITY", "default"),
        ),
    )
    discord = _parse_channel(
        raw_notif.get("discord"),
        NotificationChannelConfig(
            enabled=bool(get_env("DISCORD_WEBHOOK_URL")),
            url=get_env("DISCORD_WEBHOOK_URL"),
        ),
    )
    gotify = _parse_channel(
        raw_notif.get("gotify"),
        NotificationChannelConfig(
            enabled=bool(get_env("GOTIFY_URL") and get_env("GOTIFY_TOKEN")),
            url=get_env("GOTIFY_URL").rstrip("/"),
            token=get_env("GOTIFY_TOKEN"),
            priority=get_env("GOTIFY_PRIORITY", "5"),
        ),
    )
    telegram = _parse_channel(
        raw_notif.get("telegram"),
        NotificationChannelConfig(
            enabled=bool(get_env("TELEGRAM_BOT_TOKEN") and get_env("TELEGRAM_CHAT_ID")),
            token=get_env("TELEGRAM_BOT_TOKEN"),
            chat_id=get_env("TELEGRAM_CHAT_ID"),
        ),
    )
    webhook = _parse_channel(
        raw_notif.get("webhook"),
        NotificationChannelConfig(
            enabled=bool(get_env("WEBHOOK_URL")),
            url=get_env("WEBHOOK_URL"),
            token=get_env("WEBHOOK_TOKEN"),
        ),
    )
    # Surcharge explicite par variables d'env si renseignées
    if get_env("NTFY_URL"):
        ntfy = replace(ntfy, url=get_env("NTFY_URL").rstrip("/"))
    if get_env("NTFY_TOPIC"):
        ntfy = replace(ntfy, topic=get_env("NTFY_TOPIC"))
    if get_env("NTFY_TOKEN"):
        ntfy = replace(ntfy, token=get_env("NTFY_TOKEN"))
    if get_env("DISCORD_WEBHOOK_URL"):
        discord = replace(discord, url=get_env("DISCORD_WEBHOOK_URL"))
    if get_env("GOTIFY_URL"):
        gotify = replace(gotify, url=get_env("GOTIFY_URL").rstrip("/"))
    if get_env("GOTIFY_TOKEN"):
        gotify = replace(gotify, token=get_env("GOTIFY_TOKEN"))
    if get_env("TELEGRAM_BOT_TOKEN"):
        telegram = replace(telegram, token=get_env("TELEGRAM_BOT_TOKEN"))
    if get_env("TELEGRAM_CHAT_ID"):
        telegram = replace(telegram, chat_id=get_env("TELEGRAM_CHAT_ID"))
    if get_env("WEBHOOK_URL"):
        webhook = replace(webhook, url=get_env("WEBHOOK_URL"))
    if get_env("WEBHOOK_TOKEN"):
        webhook = replace(webhook, token=get_env("WEBHOOK_TOKEN"))

    return NotificationsConfig(
        on_sync_complete=bool(raw_notif.get("on_sync_complete", True)),
        on_changes_only=bool(raw_notif.get("on_changes_only", False)),
        on_duplicates_found=bool(raw_notif.get("on_duplicates_found", True)),
        on_error=bool(raw_notif.get("on_error", True)),
        ntfy=ntfy,
        discord=discord,
        gotify=gotify,
        telegram=telegram,
        webhook=webhook,
    )


def _load_schedule_from_sources(file_settings: dict[str, Any]) -> ScheduleConfig:
    raw = file_settings.get("schedule") if isinstance(file_settings.get("schedule"), dict) else {}
    return ScheduleConfig(
        enabled=bool(raw.get("enabled", False)),
        cron=str(raw.get("cron", "0 4 * * *")).strip() or "0 4 * * *",
        apply=bool(raw.get("apply", False)),
        notify=bool(raw.get("notify", True)),
        refresh_duplicates=bool(raw.get("refresh_duplicates", True)),
    )


def load_settings(
    env_path: Path | None = None,
    config_path: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> Settings:
    """Construit Settings (priorité : env > .env > data/settings.json > défauts)."""
    file_vars = load_env_file(env_path) if env_path is not None else {}
    env = os.environ if environ is None else environ

    def get_env(key: str, default: str = "") -> str:
        val = env.get(key)
        if val is not None and val != "":
            return val.strip()
        return file_vars.get(key, default).strip()

    def get_env_optional(key: str) -> str | None:
        if key in env:
            return env[key].strip()
        if key in file_vars:
            return file_vars[key].strip()
        return None

    data_dir = Path(get_env("REPLICARR_DATA_DIR") or get_env("STREAMING_DATA_DIR") or "data")
    stored = _load_json_dict(data_dir / "settings.json")

    def get_nested(section: str, key: str, *env_keys: str, default: str = "") -> str:
        for ek in env_keys:
            val = get_env(ek)
            if val:
                return val
        sec = stored.get(section)
        if isinstance(sec, dict) and sec.get(key) is not None and str(sec.get(key)).strip() != "":
            return str(sec.get(key)).strip()
        return default

    resolved_config = config_path or Path(
        get_env("REPLICARR_CONFIG")
        or get_env("STREAMING_CONFIG")
        or str(stored.get("config_path") or "config/platforms.json")
    )
    log_file = Path(
        get_env("REPLICARR_LOG_FILE")
        or get_env("STREAMING_LOG_FILE")
        or str(stored.get("log_file") or (data_dir / "replicarr.log"))
    )

    raw_offers = get_env("REPLICARR_OFFER_TYPES") or get_env("STREAMING_OFFER_TYPES")
    offer_types_override = validate_offer_types(parse_csv_list(raw_offers)) if raw_offers else ()
    raw_region = get_env("REPLICARR_REGION") or get_env("STREAMING_REGION")
    region_override = validate_region(raw_region) if raw_region else ""

    tmdb_section = stored.get("tmdb") if isinstance(stored.get("tmdb"), dict) else {}
    web_section = stored.get("web") if isinstance(stored.get("web"), dict) else {}

    rate_delay_val = get_env("TMDB_RATE_DELAY") or tmdb_section.get("rate_delay")
    cache_ttl_val = get_env("TMDB_CACHE_TTL") or tmdb_section.get("cache_ttl")
    nf_ttl_val = get_env("TMDB_NOT_FOUND_TTL") or tmdb_section.get("not_found_ttl")
    web_port_val = get_env("REPLICARR_PORT") or web_section.get("port")

    tag_prefix_override = get_env_optional("REPLICARR_TAG_PREFIX")
    if tag_prefix_override is None:
        tag_prefix_override = get_env_optional("STREAMING_TAG_PREFIX")

    return Settings(
        tmdb_api_key=get_nested("tmdb", "api_key", "TMDB_API_KEY"),
        tmdb_read_access_token=get_nested("tmdb", "read_access_token", "TMDB_READ_ACCESS_TOKEN"),
        jellyfin_url=get_nested("jellyfin", "url", "JELLYFIN_URL").rstrip("/"),
        jellyfin_api_key=get_nested("jellyfin", "api_key", "JELLYFIN_API_KEY"),
        jellyfin_user_id=get_nested("jellyfin", "user_id", "JELLYFIN_USER_ID"),
        radarr_url=get_nested("radarr", "url", "RADARR_URL").rstrip("/"),
        radarr_api_key=get_nested("radarr", "api_key", "RADARR_API_KEY"),
        sonarr_url=get_nested("sonarr", "url", "SONARR_URL").rstrip("/"),
        sonarr_api_key=get_nested("sonarr", "api_key", "SONARR_API_KEY"),
        config_path=resolved_config,
        data_dir=data_dir,
        log_file=log_file,
        tmdb_base_url=get_nested("tmdb", "base_url", "TMDB_BASE_URL", default=DEFAULT_TMDB_BASE_URL).rstrip("/"),
        tmdb_rate_delay=_parse_float(rate_delay_val, 0.25, "TMDB_RATE_DELAY"),
        tmdb_cache_ttl=_parse_int(cache_ttl_val, 86400, "TMDB_CACHE_TTL"),
        tmdb_not_found_ttl=_parse_int(nf_ttl_val, 604800, "TMDB_NOT_FOUND_TTL"),
        region_override=region_override,
        language_override=get_env("REPLICARR_LANGUAGE") or get_env("STREAMING_LANGUAGE"),
        offer_types_override=offer_types_override,
        tag_prefix_override=tag_prefix_override,
        include_libraries_override=parse_csv_list(
            get_env("REPLICARR_INCLUDE_LIBRARIES") or get_env("STREAMING_INCLUDE_LIBRARIES")
        ),
        exclude_libraries_override=parse_csv_list(
            get_env("REPLICARR_EXCLUDE_LIBRARIES") or get_env("STREAMING_EXCLUDE_LIBRARIES")
        ),
        web_host=get_nested("web", "host", "REPLICARR_HOST", default=DEFAULT_WEB_HOST),
        web_port=_parse_int(web_port_val, DEFAULT_WEB_PORT, "REPLICARR_PORT"),
        web_base_path=normalize_base_path(get_nested("web", "base_path", "REPLICARR_BASE_PATH", "URL_BASE")),
        web_username=get_nested("web", "username", "REPLICARR_ADMIN_USER", default="admin"),
        web_password=get_nested("web", "password", "REPLICARR_WEB_PASSWORD"),
        schedule=_load_schedule_from_sources(stored),
        notifications=_load_notifications_from_sources(stored, get_env),
    )


def save_platforms_config(path: Path, config: PlatformsConfig) -> None:
    """Écrit la configuration des plateformes au format JSON."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(config.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def load_platforms_config_from_dict(raw: dict[str, Any]) -> PlatformsConfig:
    """Valide et construit PlatformsConfig depuis un dictionnaire."""
    region = validate_region(str(raw.get("region", "FR")))
    language = str(raw.get("language", "fr-FR")).strip() or "fr-FR"
    raw_offer_types = raw.get("offer_types", ["flatrate"])
    if not isinstance(raw_offer_types, list):
        raise ValueError("La clé 'offer_types' doit être une liste (ex: ['flatrate']).")
    offer_types = validate_offer_types(raw_offer_types)
    tag_prefix = str(raw.get("tag_prefix", ""))
    tag_template = str(raw.get("tag_template", "{name} {region}")).strip() or "{name} {region}"

    include_raw = raw.get("include_libraries", [])
    exclude_raw = raw.get("exclude_libraries", [])
    if not isinstance(include_raw, list) or not isinstance(exclude_raw, list):
        raise ValueError("'include_libraries' et 'exclude_libraries' doivent être des listes.")
    include_libraries = parse_csv_list(include_raw)
    exclude_libraries = parse_csv_list(exclude_raw)

    attribution = str(raw.get("attribution", "")).strip()
    raw_platforms = raw.get("platforms")
    if not isinstance(raw_platforms, list) or not raw_platforms:
        raise ValueError("La clé 'platforms' doit être une liste non vide.")

    platforms: list[Platform] = []
    seen_keys: set[str] = set()
    seen_tags: set[str] = set()
    for idx, entry in enumerate(raw_platforms):
        if not isinstance(entry, dict):
            raise ValueError(f"Plateforme #{idx} invalide (objet attendu).")
        key = str(entry.get("key", "")).strip()
        name = str(entry.get("name", "")).strip()
        explicit_tag = str(entry.get("tag", "")).strip()
        provider_id = entry.get("provider_id")
        if not key or not name:
            raise ValueError(f"Plateforme #{idx} : 'key' et 'name' sont obligatoires.")
        if not isinstance(provider_id, int) or isinstance(provider_id, bool) or provider_id <= 0:
            raise ValueError(f"Plateforme '{key}' : 'provider_id' doit être un entier positif.")
        tag = _format_platform_tag(
            explicit_tag=explicit_tag,
            name=name,
            key=key,
            region=region,
            tag_template=tag_template,
            tag_prefix=tag_prefix,
        )
        if key in seen_keys:
            raise ValueError(f"Clé de plateforme dupliquée : {key!r}")
        if tag in seen_tags:
            raise ValueError(f"Tag de plateforme dupliqué : {tag!r}")
        seen_keys.add(key)
        seen_tags.add(tag)

        extra_raw = entry.get("extra_provider_ids", [])
        if not isinstance(extra_raw, list) or any(
            not isinstance(x, int) or isinstance(x, bool) or x <= 0 for x in extra_raw
        ):
            raise ValueError(f"Plateforme '{key}' : 'extra_provider_ids' doit être une liste d'entiers positifs.")

        keywords_raw = entry.get("match_keywords", [])
        if not isinstance(keywords_raw, list) or any(not isinstance(k, str) for k in keywords_raw):
            raise ValueError(f"Plateforme '{key}' : 'match_keywords' doit être une liste de chaînes.")

        platforms.append(
            Platform(
                key=key,
                name=name,
                tag=tag,
                provider_id=provider_id,
                extra_provider_ids=tuple(extra_raw),
                match_keywords=tuple(k.strip().lower() for k in keywords_raw if k.strip()),
                enabled=bool(entry.get("enabled", True)),
                notes=str(entry.get("notes", "")).strip(),
            )
        )

    return PlatformsConfig(
        region=region,
        attribution=attribution,
        platforms=tuple(platforms),
        language=language,
        offer_types=offer_types,
        tag_prefix=tag_prefix,
        tag_template=tag_template,
        include_libraries=include_libraries,
        exclude_libraries=exclude_libraries,
    )


def load_platforms_config(path: Path) -> PlatformsConfig:
    """Charge et valide un fichier JSON de configuration des plateformes."""
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("Le fichier de configuration des plateformes doit être un objet JSON.")
    return load_platforms_config_from_dict(raw)


def apply_config_overrides(
    config: PlatformsConfig,
    *,
    region: str | None = None,
    language: str | None = None,
    offer_types: Sequence[str] | None = None,
    tag_prefix: str | None = None,
    include_libraries: Sequence[str] | None = None,
    exclude_libraries: Sequence[str] | None = None,
) -> PlatformsConfig:
    """Applique des surcharges CLI / environnement sans modifier le fichier de config."""
    new_region = validate_region(region) if region else config.region
    new_language = language.strip() if language else config.language
    new_offers = validate_offer_types(offer_types) if offer_types else config.offer_types
    new_prefix = config.tag_prefix if tag_prefix is None else tag_prefix
    new_include = config.include_libraries if include_libraries is None else parse_csv_list(include_libraries)
    new_exclude = config.exclude_libraries if exclude_libraries is None else parse_csv_list(exclude_libraries)

    if new_prefix == config.tag_prefix:
        new_platforms = config.platforms
    else:
        rebuilt: list[Platform] = []
        seen_tags: set[str] = set()
        for p in config.platforms:
            unprefixed = (
                p.tag[len(config.tag_prefix) :]
                if config.tag_prefix and p.tag.startswith(config.tag_prefix)
                else p.tag
            )
            new_tag = f"{new_prefix}{unprefixed}" if new_prefix and not unprefixed.startswith(new_prefix) else unprefixed
            if new_tag in seen_tags:
                raise ValueError(f"Tag dupliqué après application du préfixe : {new_tag!r}")
            seen_tags.add(new_tag)
            rebuilt.append(replace(p, tag=new_tag))
        new_platforms = tuple(rebuilt)

    return replace(
        config,
        region=new_region,
        language=new_language,
        offer_types=new_offers,
        tag_prefix=new_prefix,
        include_libraries=new_include,
        exclude_libraries=new_exclude,
        platforms=new_platforms,
    )
