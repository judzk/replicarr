# Replicarr

[![CI, Security & Docker (GHCR)](https://github.com/judzk/replicarr/actions/workflows/ci.yml/badge.svg)](https://github.com/judzk/replicarr/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/judzk/replicarr)](https://github.com/judzk/replicarr/releases/latest)
[![License: MIT](https://img.shields.io/github/license/judzk/replicarr)](LICENSE)
[![Python 3.11+ stdlib](https://img.shields.io/badge/python-3.11%2B%20stdlib-blue)](pyproject.toml)
[![Security Policy](https://img.shields.io/badge/security-Trivy%20%7C%20Nuclei%20%7C%20Dependabot-success)](SECURITY.md)

Outil **libre (MIT)**, **auto-hébergeable** et **sans dépendance externe** (Python 3.11+ stdlib uniquement) pour :
1. **Tagger automatiquement** les films et séries **Jellyfin** selon leur disponibilité streaming via l'API **TMDB** (**JustWatch**).
2. **Repérer les doublons Radarr / Sonarr** (lecture seule) avec calcul de l'espace disque potentiellement libérable et export CSV/JSON.
3. **Configurer l'ensemble via une interface web intégrée** : clés API masquées, plateformes, **planificateur cron interne**, **notifications** (**ntfy, Discord, Gotify, Telegram, Webhook**), historique et journaux.

> **Attribution exigée par TMDB :** *Données de disponibilité streaming fournies par JustWatch via l'API TMDB (https://www.themoviedb.org/).*

> **Sécurité stricte :**
> - Replicarr **ne supprime jamais aucun média** (ni dans Jellyfin, ni dans Radarr, ni dans Sonarr).
> - Mode **simulation (`dry-run`) par défaut** (`--apply` requis pour écrire dans Jellyfin).
> - Sauvegarde JSON complète avant chaque modification réelle + commande `restore`.
> - Ne retire un tag que s'il l'a **lui-même posé** (registre SQLite local `applied_tags`).
> - Secrets stockés localement (`data/settings.json` en `0600` ou `.env`), **jamais** renvoyés en clair par l'API web, protection CSRF (`X-Replicarr-Request: 1`) et auth HTTP Basic optionnelle (`REPLICARR_WEB_PASSWORD`).

---

## Aperçu

![Aperçu Replicarr — cartes par service et répartition des doublons](docs/screenshots/overview.png)

![Doublons Radarr / Sonarr — espace disque potentiellement libérable](docs/screenshots/duplicates.png)

---

## Démarrage rapide (interface web)

```bash
python3 -m replicarr web
# Ouvrir http://127.0.0.1:8787
# Derrière un reverse-proxy en sous-chemin (avec ou sans StripPathPrefix) :
python3 -m replicarr web --base-path /replicarr
```

Ou avec Docker Compose (fonctionne même sans `.env` préalable ; image durcie non-root `65532:65532`, `read_only: true`, `cap_drop: ALL`, `HEALTHCHECK`) :

```bash
docker compose up -d
# Ouvrir http://127.0.0.1:8787
# Optionnel : copier .env.example en .env pour définir REPLICARR_WEB_PASSWORD, TZ, etc.
# Option Docker Hardened Image (DHI, après `docker login dhi.io`) :
PYTHON_BASE=dhi.io/python:3.13 docker compose up -d --build
```

Modèle Cosmos Cloud générique : [deploy/cosmos-compose.example.json](deploy/cosmos-compose.example.json).

L'interface web permet de déclarer et tester **TMDB**, **Jellyfin**, **Radarr** et **Sonarr**, d'éditer les plateformes (et de découvrir les vrais `provider_id` de n'importe quel pays via TMDB), de gérer la **planification cron** (désactivée par défaut) et la stack de **notifications** (**ntfy**, **Discord**, **Gotify**, **Telegram**, **Webhook**).

---

## Utilisation CLI

```bash
# Démo immédiate sans clés API (simulation locale uniquement)
python3 -m replicarr sync --demo

# Découvrir / vérifier les provider_id TMDB (lecture seule)
python3 -m replicarr list-providers --region FR --language fr-FR
python3 -m replicarr verify-providers

# Synchronisation Jellyfin (simulation par défaut)
python3 -m replicarr sync --limit 5
python3 -m replicarr sync --limit 5 --apply --notify

# Surcharges modulaires à la volée
python3 -m replicarr sync --region BE --offer-types flatrate,free --tag-prefix "stream:"
python3 -m replicarr sync --include-library "Films" --exclude-library "Archives"

# Récapitulatif des doublons Radarr / Sonarr (lecture seule)
python3 -m replicarr duplicates
python3 -m replicarr duplicates --format csv > doublons.csv

# Tester un canal de notification
python3 -m replicarr notify-test --channel ntfy
python3 -m replicarr notify-test --channel discord

# État local & restauration depuis un backup
python3 -m replicarr status
python3 -m replicarr restore --backup data/backups/<run_id>/<item_id>.json
```

---

## Compatibilité filtres par tag (Android / Android TV)

- **Jellyfin Android (mobile, `jellyfin-android`)** : enveloppe `jellyfin-web` → le filtre par **Tags** **est disponible** dans *Films / Séries* (bug connu dans l'onglet *Dossiers* non récursif).
- **Jellyfin Android TV (`jellyfin-androidtv`)** : le filtrage par **Tags** **n'est pas supporté** (issues ouvertes [#5283](https://github.com/jellyfin/jellyfin-androidtv/issues/5283) et [#4077](https://github.com/jellyfin/jellyfin-androidtv/issues/4077)). Alternative : **Collections** (`BoxSets`).

---

## Architecture & Tests

- Architecture interne : [replicarr/README.md](replicarr/README.md)
- Changelog : [CHANGELOG.md](CHANGELOG.md) · Sécurité : [SECURITY.md](SECURITY.md)
- Exemples de config : [config/platforms.json](config/platforms.json) (FR) et [config/platforms.example.json](config/platforms.example.json) (générique)
- Exemples de déploiement / cron externe (désactivés par défaut) : [deploy/](deploy/)

```bash
python3 -m unittest discover -s tests -v
```

Licence : **MIT** ([LICENSE](LICENSE)).
