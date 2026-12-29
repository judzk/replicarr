# Changelog

Toutes les modifications notables de **Replicarr** sont documentées ici.

## v0.3.10 — 2026-12-29
- Correctifs visuels sur **Aperçu** : **Répartition par plateforme** et **Historique des exécutions** repassés en pleine largeur (fin de la troncature `séri` et de la scrollbar horizontale).
- Champ `Limite (optionnel)` : neutralisation du fond bleu d'autofill navigateur (`:-webkit-autofill` + `autocomplete="off"`).
- Bandeau d'état de tâche masqué automatiquement au repos (affiché uniquement pendant une exécution, un résultat ou une erreur).
- Pluralisation française naturelle dans toute l'interface (suppression des `(s)`).

## v0.3.9 — 2026-12-29
- Refonte complète de l'interface web selon le skill **unslop** (palette graphite neutre, accent unique ambre `#e5a13d`, hiérarchie typographique en casse phrase, chiffres `tabular-nums` alignés à droite dans les tableaux, suppression des dégradés/flous/lueurs, grille 4px et rayons imbriqués, onglets soulignés, icônes SVG homogènes, anneau `:focus-visible`).

## v0.3.8 — 2026-12-29
- Boutons **Enregistrer les plateformes** ajoutés directement en haut et en bas du tableau des plateformes.
- Persistance des plateformes éditées via l'UI web dans `/app/data/platforms.json` (volume persistant Docker).

## v0.3.7 — 2026-12-29
- Date du dernier scan affichée sur chaque carte service (*Jellyfin*, *Radarr*, *Sonarr*).
- Historique des exécutions (`runs_history`) enrichi avec les scans doublons Radarr/Sonarr.

## v0.3.6 — 2026-12-29
- Vue **Aperçu** éclatée en 3 cartes distinctes (*Jellyfin*, *Radarr*, *Sonarr*) avec compteurs films / séries / épisodes et scans indépendants avec fusion automatique.
- Répartition par plateforme enrichie avec le détail films / séries.
- Correction `color-scheme: dark` pour les champs numériques et bandeau de résultat lisible.

## v0.3.5 — 2026-12-29
- Migration de l'authentification Jellyfin vers `Authorization: MediaBrowser Token="..."` (compatible Jellyfin 10.11+ / 12.x).

## v0.3.4 — 2026-12-29
- Badge visuel **Configuré / Non configuré**, placeholders explicites avec clé masquée et persistance SQLite du dernier test de connexion par service.

## v0.3.3 — 2026-12-29
- Lien direct vers `themoviedb.org/settings/api` et rappels d'emplacement des clés Jellyfin, Radarr et Sonarr.

## v0.3.2 — 2026-12-29
- Test en direct des clés API et canaux de notification **avant** sauvegarde, avec statut inline à côté de chaque bouton **Tester**.

## v0.3.1 — 2026-12-29
- Onglet **Clés API** organisé en 3 sections (*Référentiel*, *Lecteur multimédia*, *Downloaders*).
- Correction de la virgule décimale française (`0,25`), validation souple des URLs, indicateur de verrouillage par variable env et messages `URLError` détaillés.

## v0.3.0 — 2026-12-25
- Renommage en **Replicarr** : interface web intégrée, récapitulatif doublons **Radarr / Sonarr** (lecture seule + export CSV/JSON), planificateur cron interne et notifications (**ntfy, Discord, Gotify, Telegram, Webhook**).
- Support `REPLICARR_BASE_PATH` / `URL_BASE` pour déploiement derrière reverse-proxy.
