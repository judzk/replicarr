# Jellyfin Streaming Tagger

Outil **libre (MIT)** et **totalement modulable** (Python standard library, zéro dépendance externe) pour tagger automatiquement les films et séries d'un serveur **Jellyfin** selon leur disponibilité sur les plateformes de streaming via l'API **TMDB** (données **JustWatch**).

> **Attribution exigée par TMDB :** *Données de disponibilité streaming fournies par JustWatch via l'API TMDB (https://www.themoviedb.org/).*

> **Sécurité par défaut :**
> - Ne supprime **jamais** aucun média.
> - Mode **simulation (`dry-run`) par défaut** (`--apply` requis pour écrire dans Jellyfin).
> - Sauvegarde JSON complète de chaque item avant toute modification réelle + commande `restore`.
> - Ne retire un tag que s'il l'a **lui-même posé** (registre SQLite local) — les tags préexistants identiques sont conservés et signalés.
> - Respecte `LockData` / `LockedFields` (`Tags`) et préserve l'ensemble des autres métadonnées et tags personnels.

---

## Fonctionnalités modulables

- **Multi-régions** : n'importe quel code ISO-3166-1 (`FR`, `US`, `CA`, `BE`, `CH`, `DE`, `JP`…) via config, `.env` ou `--region`.
- **Types d'offres configurables** : `flatrate` (abonnement) par défaut, ou combinaison de `flatrate`, `ads`, `free`, `rent`, `buy` (`--offer-types` ou `offer_types`).
- **Format de tags libre** : `tag` explicite par plateforme, `tag_template` (`"{name} {region}"`), et `tag_prefix` optionnel (ex. `""` ou `"streaming:"`).
- **Ciblage de bibliothèques Jellyfin** : `include_libraries` / `exclude_libraries` (par nom ou ID, via `GET /Library/VirtualFolders`).
- **Découverte & vérification des plateformes** : `list-providers` pour trouver les `provider_id` TMDB de n'importe quel pays, et `verify-providers` pour détecter renommages, IDs manquants et variantes (avec pub, chaînes additionnelles) grâce à `match_keywords`.
- **API TMDB configurable** : clé v3 (`TMDB_API_KEY`) ou jeton v4 (`TMDB_READ_ACCESS_TOKEN`), `TMDB_BASE_URL`, cache SQLite (`tmdb_cache`), espacement (`TMDB_RATE_DELAY`) et retry `429 Retry-After`.
- **Déploiement libre** : Python local, Docker / Docker Compose, cron ou systemd timer (exemples fournis, désactivés par défaut).

---

## 1. Installation rapide & configuration (`.env`)

Prérequis : **Python 3.11+** (aucun `pip install` obligatoire).

```bash
cp .env.example .env
chmod 600 .env
```

Renseignez dans `.env` (ignoré par git) :
- `TMDB_API_KEY` : clé API v3 sur [themoviedb.org](https://www.themoviedb.org/) (*Paramètres → API*). *(Optionnel : `TMDB_READ_ACCESS_TOKEN` v4.)*
- `JELLYFIN_URL` : URL de votre serveur Jellyfin (ex. `https://jellyfin.example.com`).
- `JELLYFIN_API_KEY` : clé API dédiée (*Tableau de bord → Avancé → Clés API*).
- `JELLYFIN_USER_ID` *(optionnel)* : si vide, un administrateur est résolu automatiquement via `GET /Users`.

Toutes les options de surcharge (`STREAMING_REGION`, `STREAMING_OFFER_TYPES`, `STREAMING_TAG_PREFIX`, `STREAMING_INCLUDE_LIBRARIES`, `STREAMING_EXCLUDE_LIBRARIES`, `TMDB_BASE_URL`, etc.) sont documentées dans [.env.example](.env.example).

---

## 2. Configurer vos plateformes

Deux fichiers sont fournis :
- [config/platforms.json](config/platforms.json) : preset **France (`FR`, `flatrate`)** prêt à l'emploi (tags exacts `<Nom> FR`, sans préfixe).
- [config/platforms.example.json](config/platforms.example.json) : modèle générique (exemple avec `tag_prefix` et `tag_template`).

### Trouver les `provider_id` de votre pays

```bash
python3 -m streaming_tagger list-providers --region FR --language fr-FR
python3 -m streaming_tagger list-providers --region BE --language fr-BE --search disney
```

### Vérifier votre configuration en direct sur TMDB (lecture seule)

```bash
python3 -m streaming_tagger verify-providers
python3 -m streaming_tagger verify-providers --config mon-config.json
```

> **Note sur les variantes FR (preset par défaut) :** les IDs `8` (Netflix), `119` (Prime Video), `337` (Disney+), `1899` (Max / HBO Max), `381` (Canal+) et `350` (Apple TV+ / Apple TV) sont configurés par défaut. Des variantes (ex. `1796` *Netflix Standard with Ads*, `1825` *Max Amazon Channel*, `345` *Canal+ Séries*) sont signalées par `verify-providers` mais **jamais** ajoutées automatiquement.

---

## 3. Utilisation

```bash
# Test sans clé API (données d'exemple locales, simulation uniquement)
python3 -m streaming_tagger sync --demo

# Simulation réelle sur 5 titres (aucune écriture Jellyfin)
python3 -m streaming_tagger sync --limit 5

# Essai réel sur 5 titres (avec backup JSON automatique avant chaque POST)
python3 -m streaming_tagger sync --limit 5 --apply

# Exemples de surcharges modulaires à la volée
python3 -m streaming_tagger sync --region BE --offer-types flatrate,free --tag-prefix "stream:"
python3 -m streaming_tagger sync --include-library "Films" --exclude-library "Archives"

# État local (tags suivis, cache TMDB, sauvegardes)
python3 -m streaming_tagger status

# Restauration des tags d'un item depuis une sauvegarde (simulation par défaut)
python3 -m streaming_tagger restore --backup data/backups/<run_id>/<item_id>.json
```

---

## 4. Compatibilité filtres par tag (Android / Android TV)

- **Jellyfin Android (mobile, `jellyfin-android`)** : enveloppe `jellyfin-web` → le filtre par **Tags** **est disponible** dans les vues *Films / Séries* (attention à un bug connu dans l'onglet *Dossiers* non récursif).
- **Jellyfin Android TV (`jellyfin-androidtv`)** : le filtrage par **Tags** **n'est pas supporté** (issues ouvertes [#5283](https://github.com/jellyfin/jellyfin-androidtv/issues/5283) et [#4077](https://github.com/jellyfin/jellyfin-androidtv/issues/4077)).
  - **Alternative :** utiliser des **Collections** (`BoxSets`, visibles nativement sur Android TV) ou filtrer depuis l'app mobile/web.

---

## 5. Protection des tags & métadonnées Jellyfin

- **Propriété stricte** : `data/state.sqlite3` enregistre chaque couple `(item_id, tag)` posé par le script. Un tag identique déjà présent avant le script est :
  - conservé s'il concorde avec TMDB ;
  - **conservé et signalé** (`preexisting_unverified`) s'il est absent de TMDB.
- **Mises à jour sûres (`POST /Items/{itemId}`)** : lecture complète du `BaseItemDto`, modification du seul champ `Tags` (jamais `null`), préservation de tous les autres champs/tags, blocage si `LockData=True` ou `"Tags"` dans `LockedFields`, et sauvegarde JSON dans `data/backups/<run_id>/`.

---

## 6. Planification (exemples prêts, non activés)

Voir [deploy/](deploy/) :
- `Dockerfile` & `docker-compose.yml` (variables `TZ`, `CONFIG_FILE`, `DATA_DIR` configurables)
- `streaming-tagger.cron.example` (quotidien 4h ou hebdomadaire, commenté)
- `streaming-tagger.service` & `streaming-tagger.timer` (systemd, non installé/activé)

---

## 7. Tests & Licence

```bash
python3 -m unittest discover -s tests -v
```

Conception initiale : [docs/PLAN.md](docs/PLAN.md). Distribué sous licence **MIT** ([LICENSE](LICENSE)).
