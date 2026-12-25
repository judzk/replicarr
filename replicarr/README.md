# Architecture de `replicarr/`

Paquet Python 3.11+ **sans dépendance externe** (bibliothèque standard uniquement).

## Modules et responsabilités
- `config.py` : modèles typés (`Settings`, `PlatformsConfig`, `ScheduleConfig`, `NotificationsConfig`), fusion `env > .env > data/settings.json > défauts`, écriture `0600` et masquage des secrets.
- `state.py` : stockage SQLite thread-safe (`applied_tags`, `tmdb_cache` avec `offers_json` et migration auto, `runs_history`, `snapshots`).
- `tmdb.py` : client TMDB v3/v4 avec limitation de débit, retry `429 Retry-After`, cache SQLite, découverte et vérification des `provider_id`.
- `jellyfin.py` : client Jellyfin non-destructif (`GET` paginé, `GET /Users/{id}/Items/{id}`, `POST /Items/{id}` avec DTO complet, sauvegarde JSON sans écrasement). Aucune méthode de suppression.
- `arr.py` : clients **lecture seule** pour Radarr (`/api/v3/movie`) et Sonarr (`/api/v3/series`).
- `tagger.py` : logique pure de calcul de diff (`compute_tag_plan`), respect de `LockData`/`LockedFields`, propriété stricte des tags posés par Replicarr, `run_sync` et `run_restore`.
- `duplicates.py` : croisement Radarr/Sonarr × TMDB, taille disque récupérable par plateforme et export CSV/JSON.
- `notifications.py` : adaptateurs **ntfy**, **Discord**, **Gotify**, **Telegram** et **Webhook JSON** générique.
- `scheduler.py` : parseur cron 5 champs pur stdlib + thread daemon (désactivé par défaut).
- `web.py` + `ui/index.html` : serveur `ThreadingHTTPServer`, API REST (`/api/*`), protection CSRF (`X-Replicarr-Request: 1`), auth Basic optionnelle et UI web responsive sans CDN externe.
- `cli.py` : sous-commandes `web`, `sync`, `duplicates`, `notify-test`, `verify-providers`, `list-providers`, `status`, `restore`.

## Invariants
1. **Jamais de suppression de média** (ni Jellyfin, ni Radarr, ni Sonarr).
2. **Jamais de secret exposé** dans les logs, exceptions, réponses `GET /api/config` ou git.
3. **Simulation par défaut** (`apply=False`) et **backup JSON complet** avant tout `POST` Jellyfin.
4. **Propriété des tags** : seuls les couples `(item_id, tag)` présents dans `applied_tags` peuvent être retirés automatiquement.
