from __future__ import annotations

import logging
import threading
from datetime import datetime, timedelta
from typing import Callable

logger = logging.getLogger(__name__)


def _parse_cron_field(field: str, min_val: int, max_val: int) -> frozenset[int]:
    """Parse un champ cron standard (ex: '*', '*/15', '1-5', '0,30', '2-10/2')."""
    values: set[int] = set()
    for part in field.split(","):
        part = part.strip()
        if not part:
            raise ValueError(f"Champ cron vide : {field!r}")
        if "/" in part:
            range_part, step_part = part.split("/", 1)
            step = int(step_part)
            if step <= 0:
                raise ValueError(f"Pas cron invalide : {part!r}")
        else:
            range_part = part
            step = 1

        if range_part == "*":
            start, end = min_val, max_val
        elif "-" in range_part:
            a, b = range_part.split("-", 1)
            start, end = int(a), int(b)
        else:
            start = end = int(range_part)

        if start < min_val or end > max_val or start > end:
            raise ValueError(f"Plage cron hors limites [{min_val}..{max_val}] : {part!r}")
        values.update(range(start, end + 1, step))
    if not values:
        raise ValueError(f"Aucune valeur valide dans le champ cron : {field!r}")
    return frozenset(values)


class CronExpression:
    """Expression cron 5 champs (minute heure jour-du-mois mois jour-de-la-semaine 0=dim..6=sam)."""

    def __init__(self, expr: str) -> None:
        cleaned = expr.strip()
        parts = cleaned.split()
        if len(parts) != 5:
            raise ValueError(f"Expression cron invalide ({expr!r}) : 5 champs attendus.")
        self.raw = cleaned
        self.minutes = _parse_cron_field(parts[0], 0, 59)
        self.hours = _parse_cron_field(parts[1], 0, 23)
        self.days = _parse_cron_field(parts[2], 1, 31)
        self.months = _parse_cron_field(parts[3], 1, 12)
        self.weekdays = _parse_cron_field(parts[4], 0, 6)  # 0=dimanche..6=samedi
        self.day_wild = parts[2].strip() == "*"
        self.dow_wild = parts[4].strip() == "*"

    def matches(self, dt: datetime) -> bool:
        if dt.month not in self.months or dt.hour not in self.hours or dt.minute not in self.minutes:
            return False
        # Convention cron : dimanche=0 .. samedi=6 (Python weekday(): lundi=0 .. dimanche=6)
        cron_dow = (dt.weekday() + 1) % 7
        day_match = dt.day in self.days
        dow_match = cron_dow in self.weekdays
        if self.day_wild and self.dow_wild:
            return True
        if self.day_wild:
            return dow_match
        if self.dow_wild:
            return day_match
        return day_match or dow_match

    def next_after(self, after: datetime) -> datetime:
        """Calcule la prochaine minute correspondante strictement après `after`."""
        candidate = after.replace(second=0, microsecond=0) + timedelta(minutes=1)
        limit = candidate + timedelta(days=366 * 4)
        while candidate <= limit:
            if candidate.month not in self.months:
                if candidate.month == 12:
                    candidate = candidate.replace(year=candidate.year + 1, month=1, day=1, hour=0, minute=0)
                else:
                    candidate = candidate.replace(month=candidate.month + 1, day=1, hour=0, minute=0)
                continue
            cron_dow = (candidate.weekday() + 1) % 7
            day_ok = (
                True
                if (self.day_wild and self.dow_wild)
                else (cron_dow in self.weekdays if self.day_wild else (candidate.day in self.days if self.dow_wild else (candidate.day in self.days or cron_dow in self.weekdays)))
            )
            if not day_ok:
                candidate = (candidate + timedelta(days=1)).replace(hour=0, minute=0)
                continue
            if candidate.hour not in self.hours:
                candidate = (candidate + timedelta(hours=1)).replace(minute=0)
                continue
            if candidate.minute in self.minutes:
                return candidate
            candidate += timedelta(minutes=1)
        raise ValueError(f"Aucune occurrence trouvée pour le cron {self.raw!r}")


class CronScheduler:
    """Planificateur léger en arrière-plan (thread daemon, désactivé tant que enabled=False)."""

    def __init__(
        self,
        *,
        get_config: Callable[[], tuple[bool, str]],
        job_callback: Callable[[], None],
        poll_seconds: float = 20.0,
    ) -> None:
        self._get_config = get_config
        self._job_callback = job_callback
        self._poll_seconds = poll_seconds
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_fired_key: str | None = None

    def next_run_iso(self, now: datetime | None = None) -> str | None:
        enabled, expr = self._get_config()
        if not enabled:
            return None
        try:
            cron = CronExpression(expr)
            return cron.next_after(now or datetime.now()).isoformat()
        except ValueError:
            return None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._loop, name="replicarr-scheduler", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                enabled, expr = self._get_config()
                if enabled:
                    now = datetime.now()
                    key = now.strftime("%Y-%m-%d %H:%M")
                    if key != self._last_fired_key and CronExpression(expr).matches(now):
                        self._last_fired_key = key
                        logger.info("Déclenchement planifié Replicarr (%s)", expr)
                        try:
                            self._job_callback()
                        except Exception as exc:
                            logger.exception("Erreur dans la tâche planifiée : %s", exc)
            except Exception as exc:
                logger.warning("Erreur du planificateur : %s", exc)
            self._stop_event.wait(self._poll_seconds)
