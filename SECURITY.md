# Sécurité

## Principes intégrés
- **Aucune suppression de média** (clients Jellyfin, Radarr et Sonarr strictement non-destructifs pour les fichiers).
- **Mode simulation par défaut** (`--apply` requis pour modifier les tags Jellyfin) avec sauvegarde JSON complète avant chaque écriture.
- **Protection des secrets** : stockage local dans `data/settings.json` (`0600`) ou `.env` (ignoré par git), masquage systématique dans `GET /api/config`, jamais d'exposition dans les logs ou exceptions.
- **Protection web** : en-tête CSRF (`X-Replicarr-Request: 1`) sur les mutations API, authentification HTTP Basic optionnelle (`REPLICARR_WEB_PASSWORD`), écoute `127.0.0.1` par défaut.
- **Conteneur durci** : utilisateur non-root (`65532:65532`), `read_only: true`, `cap_drop: [ALL]`, `no-new-privileges:true`, support **Docker Hardened Images (DHI)**.

## Signaler une vulnérabilité
Merci de ne **pas** publier de vulnérabilité ni de secret/log contenant vos clés API dans une issue publique. Ouvrez un rapport privé via *Security Advisories* sur GitHub.
