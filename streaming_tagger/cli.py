from __future__ import annotations

import argparse
import io
import json
import logging
import sys
from pathlib import Path
from typing import Any, Sequence

from streaming_tagger import JUSTWATCH_ATTRIBUTION, __version__
from streaming_tagger.config import (
    apply_config_overrides,
    load_platforms_config,
    load_settings,
    parse_csv_list,
)
from streaming_tagger.jellyfin import JellyfinClient
from streaming_tagger.state import StateStore
from streaming_tagger.tagger import SyncReport, run_restore, run_sync
from streaming_tagger.tmdb import TmdbClient, verify_configured_providers


def _configure_logging(log_file: Path | None, verbose: bool = False) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout)]
    if log_file is not None:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.FileHandler(log_file, encoding="utf-8"))
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=handlers,
        force=True,
    )


def _format_sync_summary(report: SyncReport) -> str:
    mode = "SIMULATION (aucune écriture Jellyfin)" if report.dry_run else "APPLICATION RÉELLE"
    lines = [
        f"=== Jellyfin Streaming Tagger v{__version__} — {mode} ===",
        f"Run ID          : {report.run_id}",
        f"Région          : {report.region}",
        f"Types d'offres  : {', '.join(report.offer_types)}",
        f"Scannés         : {report.total_scanned}",
        f"À mettre à jour : {report.would_update}" if report.dry_run else f"Mis à jour      : {report.updated}",
        f"Inchangés       : {report.unchanged}",
        f"Sans TmdbId     : {report.skipped_no_tmdb}",
        f"Verrouillés     : {report.skipped_locked}",
        f"Types ignorés   : {report.skipped_type}",
        f"Erreurs         : {report.errors}",
        f"Tags préexistants concordants (conservés)   : {report.preexisting_matched_total}",
        f"Tags préexistants NON retirés (à vérifier)  : {report.preexisting_unverified_total}",
        f"Appels TMDB     : {report.tmdb_api_calls} (cache hits : {report.tmdb_cache_hits})",
        f"Source          : {report.attribution}",
    ]
    return "\n".join(lines)


class _DemoResponse:
    def __init__(self, payload: Any, status: int = 200) -> None:
        self._raw = json.dumps(payload).encode("utf-8")
        self.status = status
        self.headers: dict[str, str] = {}

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> _DemoResponse:
        return self

    def __exit__(self, *args: object) -> None:
        return None


def _build_demo_clients(examples_dir: Path, store: StateStore) -> tuple[JellyfinClient, TmdbClient]:
    jf_data = json.loads((examples_dir / "sample_jellyfin_items.json").read_text(encoding="utf-8"))
    tmdb_data = json.loads((examples_dir / "sample_tmdb_providers.json").read_text(encoding="utf-8"))
    items_by_id = {item["Id"]: item for item in jf_data["Items"]}

    def jf_opener(req: Any, timeout: int = 30) -> _DemoResponse:
        url = req.full_url
        if req.get_method() == "POST":
            raise AssertionError("Le mode --demo est strictement en simulation (aucun POST autorisé).")
        if "/Library/VirtualFolders" in url:
            return _DemoResponse([{"Name": "Films", "ItemId": "lib-movies", "CollectionType": "movies"}])
        if "/Users/" in url and "/Items/" in url:
            iid = url.rsplit("/Items/", 1)[-1].split("?", 1)[0]
            return _DemoResponse(items_by_id[iid])
        if url.endswith("/Users") or "/Users?" in url:
            return _DemoResponse([{"Id": "demo-admin", "Policy": {"IsAdministrator": True}}])
        return _DemoResponse(jf_data)

    def tmdb_opener(req: Any, timeout: int = 30) -> _DemoResponse:
        url = req.full_url
        if "/movie/" in url:
            tid = url.split("/movie/", 1)[1].split("/", 1)[0]
            payload = tmdb_data.get("movie", {}).get(tid)
        elif "/tv/" in url:
            tid = url.split("/tv/", 1)[1].split("/", 1)[0]
            payload = tmdb_data.get("tv", {}).get(tid)
        else:
            payload = None
        if payload is None:
            import urllib.error

            raise urllib.error.HTTPError(url, 404, "Not Found", hdrs=None, fp=io.BytesIO(b"{}"))
        return _DemoResponse(payload)

    jellyfin = JellyfinClient("http://demo.local", "demo-key", user_id="demo-admin", opener=jf_opener)
    tmdb = TmdbClient(api_key="demo-key", rate_delay=0.0, store=store, opener=tmdb_opener)
    return jellyfin, tmdb


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--env",
        type=Path,
        default=argparse.SUPPRESS,
        help="Chemin du fichier .env (défaut: .env)",
    )
    common.add_argument(
        "--config",
        type=Path,
        default=argparse.SUPPRESS,
        help="Chemin vers le fichier JSON des plateformes",
    )
    common.add_argument(
        "--verbose",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Logs détaillés (DEBUG)",
    )

    override_opts = argparse.ArgumentParser(add_help=False)
    override_opts.add_argument("--region", type=str, default=None, help="Code pays ISO-3166-1 (ex: FR, US, CA, BE)")
    override_opts.add_argument("--language", type=str, default=None, help="Langue TMDB (ex: fr-FR, en-US)")
    override_opts.add_argument(
        "--offer-types",
        type=str,
        default=None,
        help="Types d'offres TMDB séparés par virgules (flatrate,ads,free,rent,buy)",
    )
    override_opts.add_argument(
        "--tag-prefix",
        type=str,
        default=None,
        help="Préfixe ajouté à tous les tags gérés (ex: 'streaming:')",
    )
    override_opts.add_argument(
        "--include-library",
        dest="include_libraries",
        action="append",
        default=None,
        help="Nom ou ID d'une bibliothèque Jellyfin à inclure (répétable)",
    )
    override_opts.add_argument(
        "--exclude-library",
        dest="exclude_libraries",
        action="append",
        default=None,
        help="Nom ou ID d'une bibliothèque Jellyfin à exclure (répétable)",
    )

    parser = argparse.ArgumentParser(
        prog="streaming-tagger",
        description="Outil libre et modulable pour tagger les films et séries Jellyfin selon TMDB / JustWatch.",
        parents=[common],
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")

    subparsers = parser.add_subparsers(dest="command")

    sync_p = subparsers.add_parser(
        "sync",
        parents=[common, override_opts],
        help="Synchronise les tags streaming (simulation par défaut)",
    )
    sync_p.add_argument("--apply", action="store_true", help="Applique réellement les modifications dans Jellyfin")
    sync_p.add_argument("--limit", type=int, default=None, help="Limite le nombre d'items traités (ex: --limit 5)")
    sync_p.add_argument("--item-id", type=str, default=None, help="Cible un seul item Jellyfin par son Id")
    sync_p.add_argument(
        "--type",
        dest="item_type",
        choices=("Movie", "Series", "All"),
        default="All",
        help="Filtre Movie, Series ou All (défaut: All)",
    )
    sync_p.add_argument("--no-cache", action="store_true", help="Ignore le cache SQLite TMDB")
    sync_p.add_argument("--demo", action="store_true", help="Lance une simulation sur les données d'exemple locales")
    sync_p.add_argument("--json", action="store_true", help="Affiche aussi le rapport détaillé en JSON")

    ver_p = subparsers.add_parser(
        "verify-providers",
        parents=[common, override_opts],
        help="Vérifie les provider_id de la config sur l'API TMDB (lecture seule)",
    )
    ver_p.add_argument("--json", action="store_true", help="Sortie JSON")

    list_p = subparsers.add_parser(
        "list-providers",
        parents=[common],
        help="Liste les provider_id TMDB disponibles pour une région donnée (lecture seule)",
    )
    list_p.add_argument("--region", type=str, default=None, help="Code pays ISO-3166-1 (ex: FR, US, DE, JP)")
    list_p.add_argument("--language", type=str, default=None, help="Langue TMDB (ex: fr-FR, en-US)")
    list_p.add_argument(
        "--type",
        dest="media_type",
        choices=("movie", "tv", "both"),
        default="both",
        help="Type de catalogue (défaut: both)",
    )
    list_p.add_argument("--search", type=str, default=None, help="Filtre insensible à la casse sur le nom")
    list_p.add_argument("--json", action="store_true", help="Sortie JSON")

    subparsers.add_parser(
        "status",
        parents=[common],
        help="Affiche l'état du registre SQLite local et des sauvegardes",
    )

    rest_p = subparsers.add_parser(
        "restore",
        parents=[common],
        help="Restaure les Tags d'un item depuis un fichier de sauvegarde",
    )
    rest_p.add_argument("--backup", type=Path, required=True, help="Chemin du fichier JSON de sauvegarde")
    rest_p.add_argument("--apply", action="store_true", help="Applique réellement la restauration dans Jellyfin")

    return parser


def _resolve_effective_config(args: argparse.Namespace, settings: Any, base_config: Any) -> Any:
    offer_types = (
        parse_csv_list(args.offer_types)
        if getattr(args, "offer_types", None)
        else (settings.offer_types_override or None)
    )
    include_libs = getattr(args, "include_libraries", None)
    if include_libs is None and settings.include_libraries_override:
        include_libs = settings.include_libraries_override
    exclude_libs = getattr(args, "exclude_libraries", None)
    if exclude_libs is None and settings.exclude_libraries_override:
        exclude_libs = settings.exclude_libraries_override
    tag_prefix = getattr(args, "tag_prefix", None)
    if tag_prefix is None:
        tag_prefix = settings.tag_prefix_override
    region = getattr(args, "region", None) or settings.region_override or None
    language = getattr(args, "language", None) or settings.language_override or None
    return apply_config_overrides(
        base_config,
        region=region,
        language=language,
        offer_types=offer_types,
        tag_prefix=tag_prefix,
        include_libraries=include_libs,
        exclude_libraries=exclude_libs,
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    env_path: Path = getattr(args, "env", Path(".env"))
    config_path: Path | None = getattr(args, "config", None)
    verbose: bool = bool(getattr(args, "verbose", False))
    command = args.command or "sync"

    if args.command is None:
        args.apply = False
        args.limit = None
        args.item_id = None
        args.item_type = "All"
        args.no_cache = False
        args.demo = False
        args.json = False

    settings = load_settings(env_path=env_path, config_path=config_path)
    base_config = load_platforms_config(settings.config_path)
    config = _resolve_effective_config(args, settings, base_config)
    _configure_logging(None if getattr(args, "demo", False) else settings.log_file, verbose=verbose)

    if command == "status":
        if not settings.state_db_path.is_file():
            print("Aucune base d'état locale encore créée :", settings.state_db_path)
            print(JUSTWATCH_ATTRIBUTION)
            return 0
        with StateStore(settings.state_db_path) as store:
            stats = store.get_stats()
        backup_runs = (
            sorted(p.name for p in settings.backups_dir.iterdir() if p.is_dir())
            if settings.backups_dir.is_dir()
            else []
        )
        print(
            json.dumps(
                {**stats, "backup_runs": backup_runs, "attribution": JUSTWATCH_ATTRIBUTION},
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if command == "list-providers":
        if not settings.has_tmdb_credentials:
            print("Erreur : TMDB_API_KEY (ou TMDB_READ_ACCESS_TOKEN) manquant dans .env.", file=sys.stderr)
            return 2
        tmdb = TmdbClient(
            api_key=settings.tmdb_api_key,
            read_access_token=settings.tmdb_read_access_token,
            base_url=settings.tmdb_base_url,
            rate_delay=settings.tmdb_rate_delay,
            timeout=settings.http_timeout,
            max_retries=settings.max_retries,
        )
        kinds = ("movie", "tv") if args.media_type == "both" else (args.media_type,)
        merged: dict[int, dict[str, Any]] = {}
        for kind in kinds:
            for row in tmdb.list_watch_providers(kind, region=config.region, language=config.language):
                pid = row.get("provider_id")
                if not isinstance(pid, int):
                    continue
                entry = merged.setdefault(
                    pid,
                    {"provider_id": pid, "provider_name": str(row.get("provider_name", "")), "media_types": []},
                )
                if kind not in entry["media_types"]:
                    entry["media_types"].append(kind)
        rows = sorted(merged.values(), key=lambda r: (r["provider_name"].lower(), r["provider_id"]))
        if args.search:
            needle = args.search.strip().lower()
            rows = [r for r in rows if needle in r["provider_name"].lower()]
        if args.json:
            print(
                json.dumps(
                    {
                        "region": config.region,
                        "language": config.language,
                        "providers": rows,
                        "attribution": config.attribution or JUSTWATCH_ATTRIBUTION,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(f"=== Providers TMDB disponibles ({config.region} / {config.language}) — {len(rows)} résultat(s) ===")
            for r in rows:
                print(f"  {r['provider_id']:>5} | {r['provider_name']:<38} | {','.join(r['media_types'])}")
            print(f"\nSource : {config.attribution or JUSTWATCH_ATTRIBUTION}")
        return 0

    if command == "verify-providers":
        if not settings.has_tmdb_credentials:
            print("Erreur : TMDB_API_KEY (ou TMDB_READ_ACCESS_TOKEN) manquant dans .env.", file=sys.stderr)
            return 2
        tmdb = TmdbClient(
            api_key=settings.tmdb_api_key,
            read_access_token=settings.tmdb_read_access_token,
            base_url=settings.tmdb_base_url,
            rate_delay=settings.tmdb_rate_delay,
            timeout=settings.http_timeout,
            max_retries=settings.max_retries,
        )
        movie_providers = tmdb.list_watch_providers("movie", region=config.region, language=config.language)
        tv_providers = tmdb.list_watch_providers("tv", region=config.region, language=config.language)
        result = verify_configured_providers(config, movie_providers, tv_providers)
        if args.json:
            print(
                json.dumps(
                    {
                        "region": result.region,
                        "matches": result.matches,
                        "missing": result.missing,
                        "variants": result.variants,
                        "attribution": config.attribution or JUSTWATCH_ATTRIBUTION,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(f"=== Vérification des provider_id TMDB ({result.region} / {config.language}) ===")
            for m in result.matches:
                diff = " [NOM DIFFÉRENT]" if m["name_differs"] else ""
                print(
                    f"  OK  id={m['provider_id']:>4} | tag={m['tag']:<18} | "
                    f"config={m['configured_name']!r} | tmdb={m['tmdb_name']!r} | types={list(m['media_types'])}{diff}"
                )
            for miss in result.missing:
                print(
                    f"  ERR id={miss['provider_id']:>4} | tag={miss['tag']:<18} | INTROUVABLE sur TMDB {result.region}"
                )
            if result.variants:
                print("\nVariantes détectées (NON ajoutées automatiquement — à arbitrer) :")
                for v in result.variants:
                    print(
                        f"  INFO id={v['provider_id']:>4} | liée à={v['related_tag']:<18} | "
                        f"tmdb={v['tmdb_name']!r} | types={list(v['media_types'])}"
                    )
            print(f"\nSource : {config.attribution or JUSTWATCH_ATTRIBUTION}")
        return 1 if result.missing else 0

    if command == "restore":
        if not settings.has_jellyfin_credentials:
            print("Erreur : JELLYFIN_URL et JELLYFIN_API_KEY requis dans .env.", file=sys.stderr)
            return 2
        jellyfin = JellyfinClient(
            settings.jellyfin_url,
            settings.jellyfin_api_key,
            user_id=settings.jellyfin_user_id,
            timeout=settings.http_timeout,
        )
        with StateStore(settings.state_db_path) as store:
            res = run_restore(
                jellyfin=jellyfin,
                store=store,
                backup_path=args.backup,
                managed_tags=config.managed_tags,
                apply=bool(args.apply),
            )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    # command == "sync"
    item_types = ("Movie", "Series") if args.item_type == "All" else (args.item_type,)
    if args.demo:
        if args.apply:
            print("Erreur : --demo ne peut pas être combiné avec --apply.", file=sys.stderr)
            return 2
        examples_dir = Path(__file__).resolve().parent.parent / "examples"
        with StateStore(":memory:") as store:
            jellyfin, tmdb = _build_demo_clients(examples_dir, store)
            report = run_sync(
                jellyfin=jellyfin,
                tmdb=tmdb,
                store=store,
                config=config,
                backups_dir=settings.backups_dir,
                apply=False,
                limit=args.limit,
                item_id=args.item_id,
                item_types=item_types,
                use_cache=False,
            )
    else:
        missing = []
        if not settings.has_tmdb_credentials:
            missing.append("TMDB_API_KEY")
        if not settings.jellyfin_url:
            missing.append("JELLYFIN_URL")
        if not settings.jellyfin_api_key:
            missing.append("JELLYFIN_API_KEY")
        if missing:
            print(
                f"Clés API manquantes ({', '.join(missing)}). "
                "Renseignez-les dans .env (voir .env.example et README.md), "
                "ou testez en simulation avec : python3 -m streaming_tagger sync --demo",
                file=sys.stderr,
            )
            return 2
        with StateStore(settings.state_db_path) as store:
            jellyfin = JellyfinClient(
                settings.jellyfin_url,
                settings.jellyfin_api_key,
                user_id=settings.jellyfin_user_id,
                timeout=settings.http_timeout,
            )
            tmdb = TmdbClient(
                api_key=settings.tmdb_api_key,
                read_access_token=settings.tmdb_read_access_token,
                base_url=settings.tmdb_base_url,
                rate_delay=settings.tmdb_rate_delay,
                cache_ttl=settings.tmdb_cache_ttl,
                not_found_ttl=settings.tmdb_not_found_ttl,
                timeout=settings.http_timeout,
                max_retries=settings.max_retries,
                store=store,
            )
            report = run_sync(
                jellyfin=jellyfin,
                tmdb=tmdb,
                store=store,
                config=config,
                backups_dir=settings.backups_dir,
                apply=bool(args.apply),
                limit=args.limit,
                item_id=args.item_id,
                item_types=item_types,
                use_cache=not args.no_cache,
            )

    print(_format_sync_summary(report))
    if args.json:
        print(
            json.dumps(
                {
                    "run_id": report.run_id,
                    "dry_run": report.dry_run,
                    "region": report.region,
                    "offer_types": list(report.offer_types),
                    "actions": [a.__dict__ for a in report.actions],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    return 1 if report.errors else 0
