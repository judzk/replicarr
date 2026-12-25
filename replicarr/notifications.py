from __future__ import annotations

import json
import logging
import urllib.error
import urllib.request
from typing import Any, Callable

from replicarr import JUSTWATCH_ATTRIBUTION
from replicarr.config import NotificationChannelConfig, NotificationsConfig

logger = logging.getLogger(__name__)


class NotificationError(RuntimeError):
    """Erreur d'envoi d'une notification (sans fuite de token/webhook)."""


def _post(
    url: str,
    *,
    data: bytes,
    headers: dict[str, str],
    timeout: int = 15,
    opener: Callable[..., Any] = urllib.request.urlopen,
) -> int:
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with opener(req, timeout=timeout) as resp:
            return int(getattr(resp, "status", 200))
    except urllib.error.HTTPError as exc:
        raise NotificationError(f"HTTP {exc.code} lors de l'envoi de la notification") from None
    except (urllib.error.URLError, TimeoutError) as exc:
        raise NotificationError(f"Erreur réseau : {type(exc).__name__}") from None


def send_ntfy(
    cfg: NotificationChannelConfig,
    title: str,
    message: str,
    *,
    timeout: int = 15,
    opener: Callable[..., Any] = urllib.request.urlopen,
) -> None:
    if not cfg.url or not cfg.topic:
        raise NotificationError("ntfy : 'url' et 'topic' requis.")
    url = f"{cfg.url.rstrip('/')}/{cfg.topic.lstrip('/')}"
    headers = {
        "Title": title,
        "Priority": cfg.priority or "default",
        "Tags": "tv,mag",
        "User-Agent": "Replicarr/0.3",
        "Content-Type": "text/plain; charset=utf-8",
    }
    if cfg.token:
        headers["Authorization"] = f"Bearer {cfg.token}"
    headers.update(cfg.headers)
    _post(url, data=message.encode("utf-8"), headers=headers, timeout=timeout, opener=opener)


def send_discord(
    cfg: NotificationChannelConfig,
    title: str,
    message: str,
    *,
    timeout: int = 15,
    opener: Callable[..., Any] = urllib.request.urlopen,
) -> None:
    if not cfg.url:
        raise NotificationError("Discord : URL webhook requise.")
    payload = {
        "username": "Replicarr",
        "embeds": [
            {
                "title": title[:256],
                "description": message[:4000],
                "color": 0xF59E0B,  # Ambre Blade Runner
                "footer": {"text": JUSTWATCH_ATTRIBUTION[:200]},
            }
        ],
    }
    headers = {"Content-Type": "application/json", "User-Agent": "Replicarr/0.3"}
    headers.update(cfg.headers)
    _post(cfg.url, data=json.dumps(payload).encode("utf-8"), headers=headers, timeout=timeout, opener=opener)


def send_gotify(
    cfg: NotificationChannelConfig,
    title: str,
    message: str,
    *,
    timeout: int = 15,
    opener: Callable[..., Any] = urllib.request.urlopen,
) -> None:
    if not cfg.url or not cfg.token:
        raise NotificationError("Gotify : 'url' et 'token' requis.")
    url = f"{cfg.url.rstrip('/')}/message"
    try:
        priority = int(cfg.priority)
    except ValueError:
        priority = 5
    payload = {"title": title, "message": message, "priority": priority}
    headers = {
        "Content-Type": "application/json",
        "X-Gotify-Key": cfg.token,
        "User-Agent": "Replicarr/0.3",
    }
    headers.update(cfg.headers)
    _post(url, data=json.dumps(payload).encode("utf-8"), headers=headers, timeout=timeout, opener=opener)


def send_telegram(
    cfg: NotificationChannelConfig,
    title: str,
    message: str,
    *,
    timeout: int = 15,
    opener: Callable[..., Any] = urllib.request.urlopen,
) -> None:
    if not cfg.token or not cfg.chat_id:
        raise NotificationError("Telegram : 'token' (bot token) et 'chat_id' requis.")
    url = f"https://api.telegram.org/bot{cfg.token}/sendMessage"
    payload = {"chat_id": cfg.chat_id, "text": f"{title}\n\n{message}"[:4096]}
    headers = {"Content-Type": "application/json", "User-Agent": "Replicarr/0.3"}
    _post(url, data=json.dumps(payload).encode("utf-8"), headers=headers, timeout=timeout, opener=opener)


def send_webhook(
    cfg: NotificationChannelConfig,
    title: str,
    message: str,
    *,
    extra: dict[str, Any] | None = None,
    timeout: int = 15,
    opener: Callable[..., Any] = urllib.request.urlopen,
) -> None:
    if not cfg.url:
        raise NotificationError("Webhook : 'url' requise.")
    payload: dict[str, Any] = {
        "app": "Replicarr",
        "title": title,
        "message": message,
        "attribution": JUSTWATCH_ATTRIBUTION,
    }
    if extra:
        payload["data"] = extra
    headers = {"Content-Type": "application/json", "User-Agent": "Replicarr/0.3"}
    if cfg.token:
        headers["Authorization"] = f"Bearer {cfg.token}"
    headers.update(cfg.headers)
    _post(cfg.url, data=json.dumps(payload).encode("utf-8"), headers=headers, timeout=timeout, opener=opener)


_SENDERS = {
    "ntfy": send_ntfy,
    "discord": send_discord,
    "gotify": send_gotify,
    "telegram": send_telegram,
    "webhook": send_webhook,
}


def send_to_channel(
    name: str,
    notifications: NotificationsConfig,
    title: str,
    message: str,
    *,
    extra: dict[str, Any] | None = None,
    timeout: int = 15,
    opener: Callable[..., Any] = urllib.request.urlopen,
) -> None:
    cfg = notifications.channel(name)
    sender = _SENDERS[name]
    if name == "webhook":
        sender(cfg, title, message, extra=extra, timeout=timeout, opener=opener)  # type: ignore[call-arg]
    else:
        sender(cfg, title, message, timeout=timeout, opener=opener)


def dispatch_notification(
    notifications: NotificationsConfig,
    title: str,
    message: str,
    *,
    event: str = "sync_complete",
    has_changes: bool = True,
    extra: dict[str, Any] | None = None,
    opener: Callable[..., Any] = urllib.request.urlopen,
) -> dict[str, str]:
    """Envoie la notification à tous les canaux activés éligibles pour cet événement."""
    if event == "sync_complete":
        if not notifications.on_sync_complete:
            return {}
        if notifications.on_changes_only and not has_changes:
            return {}
    elif event == "duplicates_found":
        if not notifications.on_duplicates_found:
            return {}
    elif event == "error":
        if not notifications.on_error:
            return {}

    results: dict[str, str] = {}
    for name in _SENDERS:
        ch = notifications.channel(name)
        if not ch.enabled:
            continue
        try:
            send_to_channel(name, notifications, title, message, extra=extra, opener=opener)
            results[name] = "sent"
        except NotificationError as exc:
            logger.warning("Échec notification %s : %s", name, exc)
            results[name] = f"error: {exc}"
    return results


def format_sync_notification(
    sync_summary: dict[str, Any],
    duplicates_summary: dict[str, Any] | None = None,
) -> tuple[str, str]:
    mode = "Simulation" if sync_summary.get("dry_run") else "Appliqué"
    title = f"Replicarr — Sync {mode} ({sync_summary.get('region', 'FR')})"
    changed = sync_summary.get("would_update") if sync_summary.get("dry_run") else sync_summary.get("updated")
    lines = [
        f"Scannés : {sync_summary.get('total_scanned', 0)} | Changements : {changed} | Erreurs : {sync_summary.get('errors', 0)}",
        f"Verrouillés ignorés : {sync_summary.get('skipped_locked', 0)} | Sans TMDB : {sync_summary.get('skipped_no_tmdb', 0)}",
    ]
    if duplicates_summary is not None:
        lines.append(
            f"Doublons Radarr/Sonarr : {duplicates_summary.get('duplicates_count', 0)} titre(s) — "
            f"{duplicates_summary.get('total_size_human', '0 o')} potentiellement libérables"
        )
    lines.append(f"Source : {sync_summary.get('attribution', JUSTWATCH_ATTRIBUTION)}")
    return title, "\n".join(lines)
