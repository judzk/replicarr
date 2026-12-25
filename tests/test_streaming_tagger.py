from __future__ import annotations

import contextlib
import io
import json
import sqlite3
import tempfile
import unittest
import urllib.error
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from streaming_tagger.cli import main as cli_main
from streaming_tagger.config import (
    apply_config_overrides,
    load_env_file,
    load_platforms_config,
    load_settings,
)
from streaming_tagger.jellyfin import (
    JellyfinClient,
    JellyfinError,
    apply_tags_to_dto,
    load_item_backup,
    save_item_backup,
)
from streaming_tagger.state import StateStore
from streaming_tagger.tagger import (
    compute_desired_tags,
    compute_tag_plan,
    extract_tmdb_id,
    get_tags_lock_reason,
    run_restore,
    run_sync,
)
from streaming_tagger.tmdb import TmdbClient, TmdbError, verify_configured_providers

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = PROJECT_ROOT / "config" / "platforms.json"
EXAMPLE_CONFIG_PATH = PROJECT_ROOT / "config" / "platforms.example.json"


class FakeResponse:
    def __init__(self, payload: Any, status: int = 200, headers: dict[str, str] | None = None) -> None:
        self._raw = json.dumps(payload).encode("utf-8") if payload is not None else b""
        self.status = status
        self.headers = headers or {}

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> FakeResponse:
        return self

    def __exit__(self, *args: object) -> None:
        return None


class FakeJellyfinBackend:
    """Serveur Jellyfin simulé en mémoire vérifiant les GET/POST complets et bibliothèques."""

    def __init__(self, items: list[dict[str, Any]], libraries: list[dict[str, str]] | None = None) -> None:
        self.items = {str(i["Id"]): json.loads(json.dumps(i)) for i in items}
        self.libraries = libraries or []
        self.posts: list[tuple[str, dict[str, Any]]] = []
        self.calls: list[tuple[str, str]] = []

    def opener(self, req: Any, timeout: int = 30) -> FakeResponse:
        method = req.get_method()
        url = req.full_url
        self.calls.append((method, url))
        if method == "GET" and "/Library/VirtualFolders" in url:
            return FakeResponse(self.libraries)
        if method == "GET" and url.endswith("/Users"):
            return FakeResponse(
                [
                    {"Id": "user-normal", "Policy": {"IsAdministrator": False}},
                    {"Id": "user-admin", "Policy": {"IsAdministrator": True}},
                ]
            )
        if method == "GET" and "/Users/" in url and "/Items/" in url:
            iid = url.rsplit("/Items/", 1)[-1].split("?", 1)[0]
            return FakeResponse(self.items[iid])
        if method == "GET" and "/Items?" in url:
            qs = parse_qs(urlparse(url).query)
            parent_id = qs.get("ParentId", [None])[0]
            all_items = list(self.items.values())
            if parent_id is not None:
                all_items = [i for i in all_items if i.get("ParentId") == parent_id]
            start = int(qs.get("StartIndex", ["0"])[0])
            limit = int(qs.get("Limit", [str(len(all_items))])[0])
            page = all_items[start : start + limit]
            return FakeResponse({"Items": page, "TotalRecordCount": len(all_items)})
        if method == "POST" and "/Items/" in url:
            iid = url.rsplit("/Items/", 1)[-1].split("?", 1)[0]
            body = json.loads(req.data.decode("utf-8"))
            self.posts.append((iid, body))
            self.items[iid] = json.loads(json.dumps(body))
            return FakeResponse(None, status=204)
        raise AssertionError(f"Requête Jellyfin inattendue : {method} {url}")


class ConfigAndEnvTests(unittest.TestCase):
    def test_default_platforms_and_example_config_load(self) -> None:
        cfg = load_platforms_config(CONFIG_PATH)
        self.assertEqual(cfg.region, "FR")
        self.assertEqual(cfg.language, "fr-FR")
        self.assertEqual(cfg.offer_types, ("flatrate",))
        self.assertEqual(cfg.tag_prefix, "")
        self.assertIn("JustWatch", cfg.attribution)
        expected = {
            "Netflix FR": 8,
            "Prime Video FR": 119,
            "Disney+ FR": 337,
            "Max FR": 1899,
            "Canal+ FR": 381,
            "Apple TV+ FR": 350,
        }
        actual = {p.tag: p.provider_id for p in cfg.enabled_platforms}
        self.assertEqual(actual, expected)
        self.assertEqual(cfg.managed_tags, frozenset(expected.keys()))

        ex_cfg = load_platforms_config(EXAMPLE_CONFIG_PATH)
        self.assertEqual(ex_cfg.region, "US")
        self.assertEqual(ex_cfg.enabled_platforms[0].tag, "streaming:Example Service (US)")

    def test_config_overrides_are_modular(self) -> None:
        cfg = load_platforms_config(CONFIG_PATH)
        custom = apply_config_overrides(
            cfg,
            region="be",
            language="fr-BE",
            offer_types=("flatrate", "free"),
            tag_prefix="svod:",
            include_libraries=("Films",),
            exclude_libraries=("Privé",),
        )
        self.assertEqual(custom.region, "BE")
        self.assertEqual(custom.language, "fr-BE")
        self.assertEqual(custom.offer_types, ("flatrate", "free"))
        self.assertEqual(custom.include_libraries, ("Films",))
        self.assertEqual(custom.exclude_libraries, ("Privé",))
        self.assertIn("svod:Netflix FR", custom.managed_tags)
        # La config d'origine n'est pas mutée
        self.assertIn("Netflix FR", cfg.managed_tags)

    def test_load_env_file_and_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            env_file.write_text(
                "\n".join(
                    [
                        "# Commentaire",
                        "TMDB_API_KEY='file-tmdb'",
                        'JELLYFIN_URL="https://jf.example/"',
                        "export JELLYFIN_API_KEY=file-jf",
                        "TMDB_RATE_DELAY=0.5",
                        "STREAMING_REGION=ca",
                        "STREAMING_OFFER_TYPES=flatrate,ads",
                        "STREAMING_TAG_PREFIX=svod:",
                        "STREAMING_INCLUDE_LIBRARIES=Movies,TV",
                        "STREAMING_EXCLUDE_LIBRARIES=Concerts",
                        "TMDB_BASE_URL=https://mirror.example/3/",
                    ]
                ),
                encoding="utf-8",
            )
            parsed = load_env_file(env_file)
            self.assertEqual(parsed["TMDB_API_KEY"], "file-tmdb")
            self.assertEqual(parsed["JELLYFIN_API_KEY"], "file-jf")

            settings = load_settings(
                env_path=env_file,
                environ={"TMDB_API_KEY": "env-override"},
            )
            self.assertEqual(settings.tmdb_api_key, "env-override")
            self.assertEqual(settings.jellyfin_url, "https://jf.example")
            self.assertEqual(settings.jellyfin_api_key, "file-jf")
            self.assertEqual(settings.tmdb_rate_delay, 0.5)
            self.assertEqual(settings.region_override, "CA")
            self.assertEqual(settings.offer_types_override, ("flatrate", "ads"))
            self.assertEqual(settings.tag_prefix_override, "svod:")
            self.assertEqual(settings.include_libraries_override, ("Movies", "TV"))
            self.assertEqual(settings.exclude_libraries_override, ("Concerts",))
            self.assertEqual(settings.tmdb_base_url, "https://mirror.example/3")

    def test_invalid_duplicate_tags_and_offer_types_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.json"
            bad.write_text(
                json.dumps(
                    {
                        "region": "FR",
                        "platforms": [
                            {"key": "a", "name": "A", "tag": "Dup FR", "provider_id": 1},
                            {"key": "b", "name": "B", "tag": "Dup FR", "provider_id": 2},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                load_platforms_config(bad)

            bad_offer = Path(tmp) / "bad_offer.json"
            bad_offer.write_text(
                json.dumps(
                    {
                        "region": "FR",
                        "offer_types": ["invalid_offer"],
                        "platforms": [
                            {"key": "a", "name": "A", "provider_id": 1},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                load_platforms_config(bad_offer)


class TagLogicTests(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = load_platforms_config(CONFIG_PATH)

    def test_extract_tmdb_id_case_insensitive(self) -> None:
        self.assertEqual(extract_tmdb_id({"ProviderIds": {"tmdb": 550}}), "550")
        self.assertEqual(extract_tmdb_id({"ProviderIds": {"Tmdb": " 123 "}}), "123")
        self.assertIsNone(extract_tmdb_id({"ProviderIds": {"Imdb": "tt0137523"}}))
        self.assertIsNone(extract_tmdb_id({}))

    def test_lock_detection(self) -> None:
        self.assertIsNotNone(get_tags_lock_reason({"LockData": True}))
        self.assertIsNotNone(get_tags_lock_reason({"LockedFields": ["Overview", "Tags"]}))
        self.assertIsNotNone(get_tags_lock_reason({"LockedFields": ["tags"]}))
        self.assertIsNone(get_tags_lock_reason({"LockData": False, "LockedFields": ["Overview"]}))

    def test_compute_desired_tags_ignores_unconfigured_providers(self) -> None:
        desired = compute_desired_tags(frozenset({8, 9999, 1796, 337}), self.cfg)
        self.assertEqual(desired, {"Netflix FR": 8, "Disney+ FR": 337})

    def test_tag_ownership_protects_preexisting_tags(self) -> None:
        plan = compute_tag_plan(
            current_tags=["Favori", "Netflix FR", "Disney+ FR"],
            desired_tags={"Prime Video FR": 119},
            owned_tags={"Disney+ FR"},
            managed_tags=self.cfg.managed_tags,
        )
        self.assertEqual(plan.to_add, ("Prime Video FR",))
        self.assertEqual(plan.to_remove, ("Disney+ FR",))
        self.assertEqual(plan.preexisting_unverified, ("Netflix FR",))
        self.assertEqual(plan.new_tags, ("Favori", "Netflix FR", "Prime Video FR"))

        plan2 = compute_tag_plan(
            current_tags=["Netflix FR"],
            desired_tags={"Netflix FR": 8},
            owned_tags=set(),
            managed_tags=self.cfg.managed_tags,
        )
        self.assertFalse(plan2.needs_jellyfin_update)
        self.assertEqual(plan2.preexisting_matched, ("Netflix FR",))

        plan3 = compute_tag_plan(
            current_tags=["Perso"],
            desired_tags={},
            owned_tags={"Canal+ FR"},
            managed_tags=self.cfg.managed_tags,
        )
        self.assertFalse(plan3.needs_jellyfin_update)
        self.assertEqual(plan3.stale_owned_to_prune, ("Canal+ FR",))

    def test_apply_tags_to_dto_preserves_all_other_fields(self) -> None:
        original = {
            "Id": "item-1",
            "Name": "Inception",
            "Overview": "Un rêve dans un rêve.",
            "Genres": ["Science-Fiction"],
            "People": [{"Name": "Actor A"}],
            "ProviderIds": {"Tmdb": "27205"},
            "Tags": ["Perso"],
            "LockedFields": None,
            "LockData": False,
        }
        updated = apply_tags_to_dto(original, ["Perso", "Netflix FR", "Netflix FR", "  "])
        self.assertEqual(updated["Tags"], ["Perso", "Netflix FR"])
        self.assertEqual(updated["LockedFields"], [])
        self.assertEqual(updated["Overview"], original["Overview"])
        self.assertEqual(updated["Genres"], original["Genres"])
        self.assertEqual(updated["People"], original["People"])
        self.assertEqual(updated["ProviderIds"], original["ProviderIds"])
        self.assertEqual(original["Tags"], ["Perso"])


class TmdbAndStateTests(unittest.TestCase):
    def test_offers_cache_legacy_migration_and_rate_limit(self) -> None:
        sleeps: list[float] = []
        now = [1000.0]
        calls: list[str] = []

        def clock() -> float:
            return now[0]

        def sleep(seconds: float) -> None:
            sleeps.append(seconds)
            now[0] += seconds

        def opener(req: Any, timeout: int = 30) -> FakeResponse:
            calls.append(req.full_url)
            if "/movie/101/" in req.full_url:
                return FakeResponse(
                    {
                        "results": {
                            "US": {"flatrate": [{"provider_id": 337, "provider_name": "Disney Plus"}]},
                            "FR": {
                                "link": "https://www.themoviedb.org/movie/101/watch?locale=FR",
                                "flatrate": [{"provider_id": 8, "provider_name": "Netflix"}],
                                "rent": [{"provider_id": 119, "provider_name": "Amazon Prime Video"}],
                                "buy": [{"provider_id": 2, "provider_name": "Apple TV"}],
                                "ads": [{"provider_id": 350, "provider_name": "Apple TV"}],
                            },
                        }
                    }
                )
            return FakeResponse({"results": {}})

        with StateStore(":memory:") as store:
            client = TmdbClient(
                api_key="secret-test-key",
                rate_delay=0.25,
                cache_ttl=3600,
                store=store,
                sleep_fn=sleep,
                clock_fn=clock,
                opener=opener,
            )
            av1 = client.get_availability("movie", "101", "FR")
            self.assertEqual(av1.provider_ids, frozenset({8}))
            self.assertEqual(av1.provider_ids_for(("flatrate", "rent")), frozenset({8, 119}))
            self.assertEqual(av1.provider_ids_for(("ads",)), frozenset({350}))
            self.assertEqual(len(calls), 1)

            av2 = client.get_availability("movie", "101", "FR")
            self.assertEqual(av2.provider_ids_for(("flatrate", "rent")), frozenset({8, 119}))
            self.assertEqual(len(calls), 1)
            self.assertEqual(client.cache_hits, 1)

            client.get_availability("movie", "102", "FR")
            self.assertEqual(len(calls), 2)
            self.assertEqual(sleeps, [0.25])

            now[0] += 4000.0
            client.get_availability("movie", "101", "FR")
            self.assertEqual(len(calls), 3)

        # Migration d'une ancienne base sans colonne offers_json
        with tempfile.TemporaryDirectory() as tmp:
            legacy_db = Path(tmp) / "legacy.sqlite3"
            conn = sqlite3.connect(str(legacy_db))
            conn.execute(
                """
                CREATE TABLE tmdb_cache (
                    media_type TEXT NOT NULL,
                    tmdb_id TEXT NOT NULL,
                    region TEXT NOT NULL,
                    flatrate_json TEXT NOT NULL,
                    link TEXT,
                    fetched_at REAL NOT NULL,
                    status_code INTEGER NOT NULL,
                    PRIMARY KEY (media_type, tmdb_id, region)
                )
                """
            )
            conn.execute(
                "INSERT INTO tmdb_cache VALUES ('movie', '9', 'FR', ?, NULL, ?, 200)",
                (json.dumps([{"provider_id": 8, "provider_name": "Netflix"}]), 1000.0),
            )
            conn.commit()
            conn.close()

            with StateStore(legacy_db) as migrated:
                cached = migrated.get_cached_availability("movie", "9", "FR", 3600, 3600, now=1100.0)
                self.assertIsNotNone(cached)
                self.assertEqual(cached.provider_ids_for(("flatrate",)), frozenset({8}))  # type: ignore[union-attr]

    def test_retry_on_429_and_no_secret_leak_in_error(self) -> None:
        sleeps: list[float] = []
        attempts = [0]

        def opener(req: Any, timeout: int = 30) -> FakeResponse:
            attempts[0] += 1
            if attempts[0] == 1:
                raise urllib.error.HTTPError(
                    req.full_url,
                    429,
                    "Too Many Requests",
                    hdrs={"Retry-After": "2"},  # type: ignore[arg-type]
                    fp=io.BytesIO(b"{}"),
                )
            return FakeResponse({"results": {"FR": {"flatrate": [{"provider_id": 337, "provider_name": "Disney Plus"}]}}})

        client = TmdbClient(api_key="super-secret-key", rate_delay=0.0, sleep_fn=sleeps.append, opener=opener)
        av = client.get_flatrate_availability("tv", "42", "FR")
        self.assertEqual(av.provider_ids, frozenset({337}))
        self.assertEqual(sleeps, [2.0])

        def failing_opener(req: Any, timeout: int = 30) -> FakeResponse:
            raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", hdrs=None, fp=io.BytesIO(b"{}"))

        bad_client = TmdbClient(api_key="super-secret-key", rate_delay=0.0, opener=failing_opener)
        with self.assertRaises(TmdbError) as ctx:
            bad_client.get_availability("movie", "1", "FR")
        self.assertNotIn("super-secret-key", str(ctx.exception))

    def test_verify_providers_uses_config_match_keywords(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            custom_cfg_path = Path(tmp) / "custom.json"
            custom_cfg_path.write_text(
                json.dumps(
                    {
                        "region": "US",
                        "language": "en-US",
                        "tag_template": "{name} ({region})",
                        "platforms": [
                            {
                                "key": "crunchy",
                                "name": "Crunchyroll",
                                "provider_id": 283,
                                "match_keywords": ["crunchy"],
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            custom_cfg = load_platforms_config(custom_cfg_path)
            res = verify_configured_providers(
                custom_cfg,
                [{"provider_id": 283, "provider_name": "Crunchyroll"}],
                [{"provider_id": 1968, "provider_name": "Crunchyroll Amazon Channel"}],
            )
            self.assertEqual(res.missing, ())
            self.assertEqual([v["provider_id"] for v in res.variants], [1968])


class EndToEndSyncAndRestoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = load_platforms_config(CONFIG_PATH)

    def test_dry_run_apply_idempotence_removal_and_restore(self) -> None:
        items = [
            {
                "Id": "m1",
                "Name": "Film 1",
                "Type": "Movie",
                "ParentId": "lib-movies",
                "Overview": "Synopsis intact",
                "ProviderIds": {"Tmdb": "1"},
                "Tags": ["Perso"],
                "LockData": False,
                "LockedFields": [],
            },
            {
                "Id": "m2",
                "Name": "Film Verrouillé",
                "Type": "Movie",
                "ParentId": "lib-movies",
                "ProviderIds": {"Tmdb": "2"},
                "Tags": ["Keep"],
                "LockData": True,
                "LockedFields": [],
            },
            {
                "Id": "m3",
                "Name": "Film Tag Préexistant",
                "Type": "Movie",
                "ParentId": "lib-archive",
                "ProviderIds": {"Tmdb": "3"},
                "Tags": ["Netflix FR", "Perso3"],
                "LockData": False,
                "LockedFields": [],
            },
            {
                "Id": "m4",
                "Name": "Film Sans TMDB",
                "Type": "Movie",
                "ParentId": "lib-movies",
                "ProviderIds": {},
                "Tags": [],
            },
        ]
        libraries = [
            {"Name": "Films", "ItemId": "lib-movies", "CollectionType": "movies"},
            {"Name": "Archives", "ItemId": "lib-archive", "CollectionType": "movies"},
        ]
        backend = FakeJellyfinBackend(items, libraries=libraries)
        tmdb_state = {"1": [8, 337], "2": [119], "3": []}

        def tmdb_opener(req: Any, timeout: int = 30) -> FakeResponse:
            tid = req.full_url.split("/movie/", 1)[1].split("/", 1)[0]
            pids = tmdb_state.get(tid, [])
            return FakeResponse(
                {
                    "results": {
                        "FR": {
                            "flatrate": [{"provider_id": p, "provider_name": f"P{p}"} for p in pids],
                            "rent": [{"provider_id": 119, "provider_name": "Prime"}] if tid == "1" else [],
                        }
                    }
                }
            )

        with tempfile.TemporaryDirectory() as tmp, StateStore(":memory:") as store:
            backups = Path(tmp) / "backups"
            jf = JellyfinClient("http://jf.local", "jf-key", page_size=2, opener=backend.opener)
            tmdb = TmdbClient(api_key="tmdb-key", rate_delay=0.0, store=store, opener=tmdb_opener)

            # Test ciblage de bibliothèque (exclude Archives)
            scoped = run_sync(
                jellyfin=jf,
                tmdb=tmdb,
                store=store,
                config=apply_config_overrides(self.cfg, exclude_libraries=("Archives",)),
                backups_dir=backups,
                apply=False,
            )
            self.assertEqual(scoped.total_scanned, 3)

            # Bibliothèque inconnue -> erreur explicite
            with self.assertRaises(JellyfinError):
                run_sync(
                    jellyfin=jf,
                    tmdb=tmdb,
                    store=store,
                    config=apply_config_overrides(self.cfg, include_libraries=("Inexistante",)),
                    backups_dir=backups,
                    apply=False,
                )

            # Test offer_types=flatrate,rent
            with_rent = run_sync(
                jellyfin=jf,
                tmdb=tmdb,
                store=store,
                config=apply_config_overrides(self.cfg, offer_types=("flatrate", "rent")),
                backups_dir=backups,
                apply=False,
            )
            m1_action = next(a for a in with_rent.actions if a.item_id == "m1")
            self.assertIn("Prime Video FR", m1_action.added)

            # 1) Simulation par défaut : ZERO POST
            sim = run_sync(jellyfin=jf, tmdb=tmdb, store=store, config=self.cfg, backups_dir=backups, apply=False)
            self.assertTrue(sim.dry_run)
            self.assertEqual(sim.total_scanned, 4)
            self.assertEqual(sim.would_update, 1)
            self.assertEqual(sim.skipped_locked, 1)
            self.assertEqual(sim.skipped_no_tmdb, 1)
            self.assertEqual(sim.preexisting_unverified_total, 1)
            self.assertEqual(backend.posts, [])
            self.assertIn("JustWatch", sim.attribution)

            # 2) Application : sauvegarde créée avant POST
            applied = run_sync(jellyfin=jf, tmdb=tmdb, store=store, config=self.cfg, backups_dir=backups, apply=True)
            self.assertEqual(applied.updated, 1)
            self.assertEqual(len(backend.posts), 1)
            self.assertEqual(backend.items["m1"]["Tags"], ["Perso", "Disney+ FR", "Netflix FR"])
            self.assertEqual(backend.items["m1"]["Overview"], "Synopsis intact")
            self.assertEqual(backend.items["m2"]["Tags"], ["Keep"])
            self.assertEqual(backend.items["m3"]["Tags"], ["Netflix FR", "Perso3"])

            backup_path = Path(applied.actions[0].backup_path or "")
            self.assertTrue(backup_path.is_file())
            self.assertEqual(load_item_backup(backup_path)["Tags"], ["Perso"])

            # 3) Idempotence : 0 POST
            second = run_sync(jellyfin=jf, tmdb=tmdb, store=store, config=self.cfg, backups_dir=backups, apply=True)
            self.assertEqual(second.updated, 0)
            self.assertEqual(len(backend.posts), 1)

            # 4) Retrait quand le titre quitte Netflix FR
            tmdb_state["1"] = [337]
            removed = run_sync(
                jellyfin=jf,
                tmdb=tmdb,
                store=store,
                config=self.cfg,
                backups_dir=backups,
                apply=True,
                use_cache=False,
            )
            self.assertEqual(removed.updated, 1)
            self.assertEqual(backend.items["m1"]["Tags"], ["Perso", "Disney+ FR"])
            self.assertEqual(store.get_owned_tags("m1"), {"Disney+ FR"})

            # 5) Restauration
            dry_rest = run_restore(
                jellyfin=jf, store=store, backup_path=backup_path, managed_tags=self.cfg.managed_tags, apply=False
            )
            self.assertEqual(dry_rest["status"], "would_restore")
            done_rest = run_restore(
                jellyfin=jf, store=store, backup_path=backup_path, managed_tags=self.cfg.managed_tags, apply=True
            )
            self.assertEqual(done_rest["status"], "restored")
            self.assertEqual(backend.items["m1"]["Tags"], ["Perso"])
            self.assertEqual(store.get_owned_tags("m1"), set())

    def test_backup_roundtrip_and_cli_demo_with_prefix(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = save_item_backup(Path(tmp), "run1", {"Id": "x", "Tags": ["A"]})
            self.assertEqual(load_item_backup(p)["Tags"], ["A"])

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = cli_main(["sync", "--demo", "--config", str(CONFIG_PATH), "--tag-prefix", "svod:"])
        self.assertEqual(rc, 0)
        text = out.getvalue()
        self.assertIn("SIMULATION", text)
        self.assertIn("JustWatch", text)
        self.assertIn("svod:Netflix FR", text)


if __name__ == "__main__":
    unittest.main()
