# Plan de mise en place : Tags de disponibilité Streaming FR sur Jellyfin

L'objectif est de tagger automatiquement les films et séries présents dans Jellyfin lorsqu'ils sont disponibles en streaming par abonnement (`flatrate`) en France (ex: `Netflix FR`, `Prime Video FR`, `Disney+ FR`). Les tags apparaîtront nativement sur la fiche des médias et dans les filtres de l'application **Jellyfin Android / Android TV**.

---

## 1. Prérequis et clés API

Avant d'écrire ou de déployer le script, il faut récupérer deux accès :

1. **Clé API TMDB (gratuite)** :
   - Créer un compte sur [themoviedb.org](https://www.themoviedb.org/).
   - Aller dans *Paramètres → API* et demander une clé API (version 3).
2. **Clé API Jellyfin** :
   - Dans Jellyfin : *Tableau de bord → Avancé → Clés API*.
   - Créer une nouvelle clé dédiée (ex: `StreamingTagger`).
3. **URL de votre serveur Jellyfin** (ex: `http://192.168.1.50:8096`).

---

## 2. Configuration des plateformes cibles

Dans l'API TMDB (`watch/providers`), chaque plateforme en France (`FR`) possède un `provider_id` fixe. Voici les principaux pour la France :

| Plateforme | `provider_id` TMDB | Tag Jellyfin suggéré |
| :--- | :--- | :--- |
| Netflix | `8` | `Netflix FR` |
| Amazon Prime Video | `119` | `Prime Video FR` |
| Disney+ | `337` | `Disney+ FR` |
| Max | `1899` | `Max FR` |
| Canal+ | `381` | `Canal+ FR` |
| Apple TV+ | `350` | `Apple TV+ FR` |

---

## 3. Logique du script de synchronisation

Le script (en Python, ou équivalent dans un workflow **n8n**) suit un cycle idempotent pour pouvoir être exécuté régulièrement sans créer de doublons ni laisser de tags obsolètes :

### Étape A : Récupérer le catalogue Jellyfin
- Appel : `GET {JELLYFIN_URL}/Items?IncludeItemTypes=Movie,Series&Recursive=true&Fields=ProviderIds,Tags`
- Header : `X-Emby-Token: {JELLYFIN_API_KEY}`
- On extrait pour chaque item : `Id`, `Name`, `Type` (`Movie` ou `Series`), `ProviderIds.Tmdb`, et la liste actuelle `Tags`.

### Étape B : Vérifier la disponibilité sur TMDB (Région `FR`)
- Si l'item possède un `TmdbId` :
  - Pour un film : `GET https://api.themoviedb.org/3/movie/{tmdb_id}/watch/providers?api_key={TMDB_API_KEY}`
  - Pour une série : `GET https://api.themoviedb.org/3/tv/{tmdb_id}/watch/providers?api_key={TMDB_API_KEY}`
- On lit la liste `results.FR.flatrate` (streaming inclus dans l'abonnement, hors achat/location).
- On construit la liste des tags gérés qui devraient être présents sur ce média (ex: `["Netflix FR"]`).

### Étape C : Mettre à jour les tags dans Jellyfin (sans écraser les autres)
- On compare les tags actuels gérés par le script avec les nouveaux tags calculés.
- S'il n'y a aucun changement, on ne fait rien.
- S'il y a un changement (ex: un film vient d'arriver sur Netflix, ou vient de le quitter) :
  1. On récupère l'objet complet de l'item via `GET {JELLYFIN_URL}/Users/{USER_ID}/Items/{ITEM_ID}`.
  2. On met à jour le champ `Tags` (en conservant tous les autres tags personnels non gérés par le script).
  3. On renvoie l'objet mis à jour via `POST {JELLYFIN_URL}/Items/{ITEM_ID}`.

*(Note : penser à ajouter un petit délai `time.sleep(0.25)` entre chaque appel TMDB pour rester largement sous la limite de requêtes de l'API.)*

---

## 4. Déploiement et automatisation

1. **Environnement d'exécution** :
   - Déployer le script sur le même serveur que Jellyfin (via un script Python avec `requests`, ou via un conteneur/cron léger).
2. **Fréquence (Cron)** :
   - Les catalogues de streaming changeant généralement en début de mois ou chaque semaine, une exécution **1 fois par semaine** (ou 1 fois par nuit à 4h du matin) est largement suffisante :
     ```cron
     0 4 * * * /usr/bin/python3 /opt/jellyfin-streaming-tags/sync.py >> /var/log/jellyfin-tags.log 2>&1
     ```
3. **Gestion de l'erreur** :
   - Ajouter un bloc `try/except` autour des appels API pour qu'un film sans `TmdbId` ou une erreur réseau temporaire ne bloque pas tout le script.

---

## 5. Vérification sur Jellyfin Android

1. Ouvrir l'application **Jellyfin Android**.
2. Aller sur la fiche d'un film/série connu pour être sur Netflix FR : le tag `Netflix FR` doit apparaître dans la section **Tags** / métadonnées.
3. Dans une bibliothèque (Films ou Séries), utiliser l'icône **Filtrer** → **Tags** → cocher `Netflix FR` pour afficher d'un seul coup tous les doublons potentiels.

---

## 6. Évolutions possibles (Nettoyage futur)

Une fois ce système en place et fiable, tu pourras facilement l'étendre pour :
- Envoyer un récapitulatif périodique (Discord / Telegram / Gotify) listant les nouveaux doublons détectés et leur poids sur le disque.
- Ajouter un tag dans **Radarr / Sonarr** (`sur-netflix`) pour identifier rapidement les fichiers à supprimer quand l'espace disque vient à manquer.