from __future__ import annotations

import base64
import contextlib
import io
import json
import os
import sqlite3
import stat
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from replicarr import __version__
from replicarr.arr import RadarrClient, SonarrClient
from replicarr.cli import main as cli_main
from replicarr.config import (
    NotificationChannelConfig,
    NotificationsConfig,
    apply_config_overrides,
    load_env_file,
    load_platforms_config,
    load_settings,
    mask_secret,
)
from replicarr.duplicates import build_duplicates_report, export_duplicates_csv, format_bytes
from replicarr.jellyfin import (
    JellyfinClient,
    JellyfinError,
    apply_tags_to_dto,
    load_item_backup,
    save_item_backup,
)
from replicarr.notifications import dispatch_notification, format_sync_notification, send_to_channel
from replicarr.scheduler import CronExpression
from replicarr.state import StateStore
from replicarr.tagger import (
    compute_desired_tags,
    compute_tag_plan,
    extract_tmdb_id,
    get_tags_lock_reason,
    run_restore,
    run_sync,
)
from replicarr.tmdb import TmdbClient, TmdbError, verify_configured_providers
from replicarr.web import ReplicarrApp, _make_handler, _merge_duplicates_payload, _summarize_duplicates_snapshot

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
    def __init__(self, items: list[dict[str, Any]], libraries: list[dict[str, str]] | None = None) -> None:
        self.items = {str(i["Id"]): json.loads(json.dumps(i)) for i in items}
        self.libraries = libraries or []
        self.posts: list[tuple[str, dict[str, Any]]] = []
        self.auth_headers: list[str] = []

    def opener(self, req: Any, timeout: int = 30) -> FakeResponse:
        method = req.get_method()
        url = req.full_url
        self.auth_headers.append(req.get_header("Authorization") or "")
        if method == "GET" and "/Library/VirtualFolders" in url:
            return FakeResponse(self.libraries)
        if method == "GET" and url.endswith("/Users"):
            return FakeResponse([{"Id": "user-admin", "Policy": {"IsAdministrator": True}}])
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
            return FakeResponse({"Items": all_items[start : start + limit], "TotalRecordCount": len(all_items)})
        if method == "POST" and "/Items/" in url:
            iid = url.rsplit("/Items/", 1)[-1].split("?", 1)[0]
            body = json.loads(req.data.decode("utf-8"))
            self.posts.append((iid, body))
            self.items[iid] = json.loads(json.dumps(body))
            return FakeResponse(None, status=204)
        raise AssertionError(f"Requête Jellyfin inattendue : {method} {url}")


class ConfigAndSecretTests(unittest.TestCase):
    def test_mask_secret_and_configs(self) -> None:
        self.assertEqual(mask_secret(""), "")
        self.assertEqual(mask_secret("abc"), "••••••")
        self.assertEqual(mask_secret("supersecret1234"), "••••••1234")

        cfg = load_platforms_config(CONFIG_PATH)
        self.assertEqual(cfg.region, "FR")
        self.assertEqual(
            {p.tag: p.provider_id for p in cfg.enabled_platforms},
            {
                "Netflix FR": 8,
                "Prime Video FR": 119,
                "Disney+ FR": 337,
                "Max FR": 1899,
                "Canal+ FR": 381,
                "Apple TV+ FR": 350,
            },
        )
        ex = load_platforms_config(EXAMPLE_CONFIG_PATH)
        self.assertEqual(ex.enabled_platforms[0].tag, "streaming:Example Service (US)")

    def test_env_precedence_over_settings_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            data_dir.mkdir()
            (data_dir / "settings.json").write_text(
                json.dumps(
                    {
                        "tmdb": {"api_key": "json-tmdb"},
                        "radarr": {"url": "http://radarr.local:7878", "api_key": "json-radarr"},
                        "schedule": {"enabled": True, "cron": "30 3 * * *", "apply": False},
                    }
                ),
                encoding="utf-8",
            )
            env_file = Path(tmp) / ".env"
            env_file.write_text("TMDB_API_KEY=env-tmdb\nREPLICARR_DATA_DIR=" + str(data_dir) + "\n", encoding="utf-8")
            settings = load_settings(env_path=env_file, environ={})
            self.assertEqual(settings.tmdb_api_key, "env-tmdb")
            self.assertEqual(settings.radarr_api_key, "json-radarr")
            self.assertTrue(settings.schedule.enabled)
            self.assertEqual(settings.schedule.cron, "30 3 * * *")
            pub = settings.to_public_dict()
            self.assertNotIn("env-tmdb", json.dumps(pub))
            self.assertNotIn("json-radarr", json.dumps(pub))
            self.assertTrue(pub["tmdb"]["has_api_key"])

    def test_invalid_configs_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.json"
            bad.write_text(
                json.dumps({"region": "FR", "offer_types": ["nope"], "platforms": [{"key": "a", "name": "A", "provider_id": 1}]}),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                load_platforms_config(bad)

            env_f = Path(tmp) / ".env"
            env_f.write_text("export FOO='bar'\n# c\n", encoding="utf-8")
            self.assertEqual(load_env_file(env_f), {"FOO": "bar"})


class TagAndTmdbTests(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = load_platforms_config(CONFIG_PATH)

    def test_tag_ownership_locks_and_dto_preservation(self) -> None:
        self.assertEqual(extract_tmdb_id({"ProviderIds": {"tmdb": 550}}), "550")
        self.assertIsNotNone(get_tags_lock_reason({"LockData": True}))
        self.assertIsNotNone(get_tags_lock_reason({"LockedFields": ["tags"]}))
        self.assertEqual(compute_desired_tags(frozenset({8, 1796, 337}), self.cfg), {"Netflix FR": 8, "Disney+ FR": 337})

        plan = compute_tag_plan(["Perso", "Netflix FR", "Disney+ FR"], {"Prime Video FR": 119}, {"Disney+ FR"}, self.cfg.managed_tags)
        self.assertEqual(plan.to_add, ("Prime Video FR",))
        self.assertEqual(plan.to_remove, ("Disney+ FR",))
        self.assertEqual(plan.preexisting_unverified, ("Netflix FR",))
        self.assertEqual(plan.new_tags, ("Perso", "Netflix FR", "Prime Video FR"))

        orig = {"Id": "1", "Overview": "Intact", "Tags": ["Perso"], "LockedFields": None}
        upd = apply_tags_to_dto(orig, ["Perso", "Netflix FR", "Netflix FR"])
        self.assertEqual(upd["Tags"], ["Perso", "Netflix FR"])
        self.assertEqual(upd["LockedFields"], [])
        self.assertEqual(upd["Overview"], "Intact")
        self.assertEqual(orig["Tags"], ["Perso"])

    def test_tmdb_cache_migration_429_and_verify_keywords(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            legacy_db = Path(tmp) / "legacy.sqlite3"
            conn = sqlite3.connect(str(legacy_db))
            conn.execute(
                "CREATE TABLE tmdb_cache (media_type TEXT, tmdb_id TEXT, region TEXT, flatrate_json TEXT, link TEXT, fetched_at REAL, status_code INTEGER, PRIMARY KEY (media_type, tmdb_id, region))"
            )
            conn.execute("INSERT INTO tmdb_cache VALUES ('movie', '9', 'FR', ?, NULL, 1000.0, 200)", (json.dumps([{"provider_id": 8}]),))
            conn.commit()
            conn.close()
            with StateStore(legacy_db) as st:
                cached = st.get_cached_availability("movie", "9", "FR", 3600, 3600, now=1100.0)
                self.assertEqual(cached.provider_ids_for(("flatrate",)), frozenset({8}))  # type: ignore[union-attr]

        sleeps: list[float] = []
        attempts = [0]

        def opener(req: Any, timeout: int = 30) -> FakeResponse:
            attempts[0] += 1
            if attempts[0] == 1:
                raise urllib.error.HTTPError(req.full_url, 429, "Too Many", hdrs={"Retry-After": "1"}, fp=io.BytesIO(b"{}"))  # type: ignore[arg-type]
            return FakeResponse({"results": {"FR": {"flatrate": [{"provider_id": 337}], "rent": [{"provider_id": 119}]}}})

        with StateStore(":memory:") as store:
            client = TmdbClient(api_key="top-secret", rate_delay=0.0, store=store, sleep_fn=sleeps.append, opener=opener)
            av = client.get_availability("movie", "1", "FR")
            self.assertEqual(av.provider_ids_for(("flatrate", "rent")), frozenset({337, 119}))
            self.assertEqual(sleeps, [1.0])

        def fail_opener(req: Any, timeout: int = 30) -> FakeResponse:
            raise urllib.error.HTTPError(req.full_url, 401, "No", hdrs=None, fp=io.BytesIO(b"{}"))

        with self.assertRaises(TmdbError) as ctx:
            TmdbClient(api_key="top-secret", rate_delay=0.0, opener=fail_opener).test_connection()
        self.assertNotIn("top-secret", str(ctx.exception))

        res = verify_configured_providers(
            self.cfg,
            [{"provider_id": 8, "provider_name": "Netflix"}, {"provider_id": 1796, "provider_name": "Netflix Standard with Ads"}],
            [{"provider_id": 350, "provider_name": "Apple TV"}],
        )
        self.assertIn(1796, [v["provider_id"] for v in res.variants])


class SyncDuplicatesNotificationsCronTests(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = load_platforms_config(CONFIG_PATH)

    def test_sync_and_restore_and_history(self) -> None:
        items = [
            {"Id": "m1", "Name": "Film 1", "Type": "Movie", "ParentId": "lib-1", "ProviderIds": {"Tmdb": "1"}, "Tags": ["Perso"], "LockData": False, "LockedFields": []},
            {"Id": "m2", "Name": "Locked", "Type": "Movie", "ParentId": "lib-1", "ProviderIds": {"Tmdb": "2"}, "Tags": [], "LockData": True, "LockedFields": []},
        ]
        backend = FakeJellyfinBackend(items, libraries=[{"Name": "Films", "ItemId": "lib-1"}])
        tmdb_map = {"1": [8, 337], "2": [119]}

        def tmdb_opener(req: Any, timeout: int = 30) -> FakeResponse:
            tid = req.full_url.split("/movie/", 1)[1].split("/", 1)[0]
            return FakeResponse({"results": {"FR": {"flatrate": [{"provider_id": p} for p in tmdb_map.get(tid, [])]}}})

        with tempfile.TemporaryDirectory() as tmp, StateStore(":memory:") as store:
            jf = JellyfinClient("http://jf.local", "k", opener=backend.opener)
            tmdb = TmdbClient(api_key="k", rate_delay=0.0, store=store, opener=tmdb_opener)
            backups = Path(tmp) / "backups"

            sim = run_sync(jellyfin=jf, tmdb=tmdb, store=store, config=self.cfg, backups_dir=backups, apply=False)
            self.assertEqual(sim.would_update, 1)
            self.assertEqual(backend.posts, [])
            self.assertTrue(all(h.startswith("MediaBrowser ") and 'Token="k"' in h for h in backend.auth_headers))

            app = run_sync(jellyfin=jf, tmdb=tmdb, store=store, config=self.cfg, backups_dir=backups, apply=True)
            self.assertEqual(app.updated, 1)
            self.assertEqual(backend.items["m1"]["Tags"], ["Perso", "Disney+ FR", "Netflix FR"])
            self.assertEqual(len(store.get_recent_runs()), 2)

            bpath = Path(app.actions[0].backup_path or "")
            self.assertEqual(load_item_backup(bpath)["Tags"], ["Perso"])
            done = run_restore(jellyfin=jf, store=store, backup_path=bpath, managed_tags=self.cfg.managed_tags, apply=True)
            self.assertEqual(done["status"], "restored")
            self.assertEqual(backend.items["m1"]["Tags"], ["Perso"])

            with self.assertRaises(JellyfinError):
                run_sync(jellyfin=jf, tmdb=tmdb, store=store, config=apply_config_overrides(self.cfg, include_libraries=("Missing",)), backups_dir=backups)

    def test_duplicates_radarr_sonarr_read_only_and_csv(self) -> None:
        arr_methods: list[str] = []

        def radarr_opener(req: Any, timeout: int = 30) -> FakeResponse:
            arr_methods.append(req.get_method())
            if req.full_url.endswith("/qualityprofile"):
                return FakeResponse([{"id": 1, "name": "HD-1080p"}])
            return FakeResponse(
                [
                    {"id": 10, "title": "Blade Runner", "year": 1982, "tmdbId": 78, "sizeOnDisk": 10 * 1024**3, "hasFile": True, "path": "/movies/Blade Runner", "qualityProfileId": 1, "monitored": True},
                    {"id": 11, "title": "No File Movie", "year": 2020, "tmdbId": 99, "sizeOnDisk": 0, "hasFile": False, "path": "/movies/x", "qualityProfileId": 1},
                ]
            )

        def sonarr_opener(req: Any, timeout: int = 30) -> FakeResponse:
            arr_methods.append(req.get_method())
            if req.full_url.endswith("/qualityprofile"):
                return FakeResponse([{"id": 2, "name": "WEB-2160p"}])
            return FakeResponse(
                [
                    {"id": 20, "title": "Andor", "year": 2022, "tmdbId": 83867, "statistics": {"sizeOnDisk": 20 * 1024**3, "episodeFileCount": 12}, "path": "/tv/Andor", "qualityProfileId": 2, "monitored": True}
                ]
            )

        def tmdb_opener(req: Any, timeout: int = 30) -> FakeResponse:
            if "/movie/78/" in req.full_url:
                return FakeResponse({"results": {"FR": {"link": "https://tmdb/78", "flatrate": [{"provider_id": 8}]}}})
            if "/tv/83867/" in req.full_url:
                return FakeResponse({"results": {"FR": {"link": "https://tmdb/83867", "flatrate": [{"provider_id": 337}]}}})
            return FakeResponse({"results": {}})

        with StateStore(":memory:") as store:
            rep = build_duplicates_report(
                config=self.cfg,
                tmdb=TmdbClient(api_key="k", rate_delay=0.0, store=store, opener=tmdb_opener),
                radarr=RadarrClient("http://r", "rk", opener=radarr_opener),
                sonarr=SonarrClient("http://s", "sk", opener=sonarr_opener),
            )
            self.assertTrue(all(m == "GET" for m in arr_methods))
            self.assertEqual(len(rep.duplicates), 2)
            self.assertEqual(rep.duplicates[0].title, "Andor")  # plus gros en premier
            self.assertEqual(rep.total_size_bytes, 30 * 1024**3)
            self.assertEqual(format_bytes(rep.total_size_bytes), "30.00 Go")
            csv_text = export_duplicates_csv(rep.to_dict())
            self.assertIn("Blade Runner", csv_text)
            self.assertIn("Disney+ FR", csv_text)
            rep_dict = rep.to_dict()
            self.assertEqual(rep_dict["movies_count"], 1)
            self.assertEqual(rep_dict["series_count"], 1)
            self.assertEqual(rep_dict["by_platform"]["Netflix FR"]["movies_count"], 1)
            self.assertEqual(rep_dict["by_platform"]["Disney+ FR"]["series_count"], 1)

            # Fusion partielle : scanner seulement sonarr conserve radarr
            sonarr_only = {"duplicates": [d for d in rep_dict["duplicates"] if d["source"] == "sonarr"], "sonarr_scanned": 1, "radarr_scanned": 0}
            merged = _merge_duplicates_payload(rep_dict, sonarr_only, {"sonarr"})
            self.assertEqual(merged["duplicates_count"], 2)
            self.assertEqual(merged["movies_count"], 1)
            self.assertEqual(merged["series_count"], 1)
            summary = _summarize_duplicates_snapshot({"updated_at": "2026-12-29T19:00:00Z", "payload": merged})
            self.assertEqual(summary["radarr_dups_count"], 1)  # type: ignore[index]
            self.assertEqual(summary["sonarr_dups_count"], 1)  # type: ignore[index]

    def test_notifications_all_channels(self) -> None:
        sent: list[tuple[str, str, dict[str, str], bytes]] = []

        def opener(req: Any, timeout: int = 15) -> FakeResponse:
            sent.append((req.get_method(), req.full_url, dict(req.header_items()), req.data or b""))
            return FakeResponse({"ok": True}, status=200)

        notifs = NotificationsConfig(
            on_sync_complete=True,
            on_changes_only=False,
            ntfy=NotificationChannelConfig(enabled=True, url="https://ntfy.example", topic="replicarr", token="ntfy-tok", priority="high"),
            discord=NotificationChannelConfig(enabled=True, url="https://discord.example/hook"),
            gotify=NotificationChannelConfig(enabled=True, url="https://gotify.example", token="g-tok", priority="7"),
            telegram=NotificationChannelConfig(enabled=True, token="tg-tok", chat_id="42"),
            webhook=NotificationChannelConfig(enabled=True, url="https://hook.example", token="w-tok"),
        )
        title, msg = format_sync_notification({"dry_run": True, "region": "FR", "total_scanned": 5, "would_update": 2, "errors": 0}, {"duplicates_count": 1, "total_size_human": "10.00 Go"})
        res = dispatch_notification(notifs, title, msg, event="sync_complete", has_changes=True, opener=opener)
        self.assertEqual(set(res.keys()), {"ntfy", "discord", "gotify", "telegram", "webhook"})
        self.assertTrue(all(v == "sent" for v in res.values()))
        self.assertEqual(len(sent), 5)

        # on_changes_only bloque si has_changes=False
        only_chg = NotificationsConfig(on_sync_complete=True, on_changes_only=True, ntfy=notifs.ntfy)
        self.assertEqual(dispatch_notification(only_chg, "T", "M", has_changes=False, opener=opener), {})
        send_to_channel("ntfy", notifs, "T", "M", opener=opener)

    def test_cron_expression(self) -> None:
        daily = CronExpression("0 4 * * *")
        self.assertTrue(daily.matches(datetime(2026, 12, 26, 4, 0)))
        self.assertFalse(daily.matches(datetime(2026, 12, 26, 5, 0)))
        self.assertEqual(daily.next_after(datetime(2026, 12, 25, 20, 0)), datetime(2026, 12, 26, 4, 0))

        weekly = CronExpression("30 2 * * 0")  # dimanche=0
        nxt = weekly.next_after(datetime(2026, 12, 25, 20, 0))  # vendredi 25 déc -> dimanche 27 déc
        self.assertEqual(nxt, datetime(2026, 12, 27, 2, 30))

        with self.assertRaises(ValueError):
            CronExpression("bad cron")

    def test_web_api_security_masking_csrf_and_auth(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            cfg_file = Path(tmp) / "platforms.json"
            cfg_file.write_text(CONFIG_PATH.read_text(encoding="utf-8"), encoding="utf-8")
            env_file = Path(tmp) / ".env"
            env_file.write_text(f"REPLICARR_DATA_DIR={data_dir}\nREPLICARR_WEB_PASSWORD=secretpass\n", encoding="utf-8")

            app = ReplicarrApp(env_path=env_file, config_path=cfg_file)
            server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(app))
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                base = f"http://127.0.0.1:{port}"
                # Sans auth -> 401
                with self.assertRaises(urllib.error.HTTPError) as unauth:
                    urllib.request.urlopen(base + "/api/status", timeout=5)
                self.assertEqual(unauth.exception.code, 401)

                auth_hdr = "Basic " + base64.b64encode(b"admin:secretpass").decode()
                # Page HTML servie avec version
                html_req = urllib.request.Request(base + "/", headers={"Authorization": auth_hdr})
                html = urllib.request.urlopen(html_req, timeout=5).read().decode("utf-8")
                self.assertIn("REPLICARR", html)
                self.assertIn(f"v{__version__}", html)

                # Mutation sans CSRF -> 403
                bad_req = urllib.request.Request(
                    base + "/api/config",
                    data=b"{}",
                    method="PUT",
                    headers={"Authorization": auth_hdr, "Content-Type": "application/json"},
                )
                with self.assertRaises(urllib.error.HTTPError) as csrf_err:
                    urllib.request.urlopen(bad_req, timeout=5)
                self.assertEqual(csrf_err.exception.code, 403)

                # Mutation valide : sauvegarde clé TMDB en 0600, jamais renvoyée en clair
                put_req = urllib.request.Request(
                    base + "/api/config",
                    data=json.dumps({"tmdb": {"api_key": "my-real-tmdb-secret-9876"}, "schedule": {"enabled": False, "cron": "0 4 * * *"}}).encode(),
                    method="PUT",
                    headers={"Authorization": auth_hdr, "X-Replicarr-Request": "1", "Content-Type": "application/json"},
                )
                put_res = json.loads(urllib.request.urlopen(put_req, timeout=5).read().decode())
                self.assertTrue(put_res["config"]["tmdb"]["has_api_key"])
                self.assertNotIn("my-real-tmdb-secret-9876", json.dumps(put_res))
                self.assertEqual(put_res["config"]["tmdb"]["api_key_masked"], "••••••9876")

                settings_path = data_dir / "settings.json"
                self.assertEqual(stat.S_IMODE(os.stat(settings_path).st_mode), 0o600)

                # Mise à jour sans ressaisir la clé -> clé existante préservée
                put_req2 = urllib.request.Request(
                    base + "/api/config",
                    data=json.dumps({"tmdb": {"api_key": "", "rate_delay": 0.5}}).encode(),
                    method="PUT",
                    headers={"Authorization": auth_hdr, "X-Replicarr-Request": "1", "Content-Type": "application/json"},
                )
                put_res2 = json.loads(urllib.request.urlopen(put_req2, timeout=5).read().decode())
                self.assertTrue(put_res2["config"]["tmdb"]["has_api_key"])
                self.assertEqual(put_res2["config"]["tmdb"]["rate_delay"], 0.5)

                # Virgule française acceptée pour rate_delay + URL complète avec sous-chemin acceptée
                put_comma = urllib.request.Request(
                    base + "/api/config",
                    data=json.dumps(
                        {
                            "tmdb": {"rate_delay": "0,25"},
                            "radarr": {"url": "https://media.example.com/movies/"},
                            "sonarr": {"url": "http://Sonarr:8989"},
                        }
                    ).encode(),
                    method="PUT",
                    headers={"Authorization": auth_hdr, "X-Replicarr-Request": "1", "Content-Type": "application/json"},
                )
                comma_res = json.loads(urllib.request.urlopen(put_comma, timeout=5).read().decode())
                self.assertEqual(comma_res["config"]["tmdb"]["rate_delay"], 0.25)
                self.assertEqual(comma_res["config"]["radarr"]["url"], "https://media.example.com/movies")
                self.assertEqual(comma_res["config"]["sonarr"]["url"], "http://Sonarr:8989")

                # URL sans schéma -> 400 explicite
                bad_url = urllib.request.Request(
                    base + "/api/config",
                    data=json.dumps({"radarr": {"url": "radarr:7878"}}).encode(),
                    method="PUT",
                    headers={"Authorization": auth_hdr, "X-Replicarr-Request": "1", "Content-Type": "application/json"},
                )
                with self.assertRaises(urllib.error.HTTPError) as url_err:
                    urllib.request.urlopen(bad_url, timeout=5)
                self.assertEqual(url_err.exception.code, 400)

                # Les 3 sections demandées sont présentes dans l'UI
                self.assertIn("1. Référentiel", html)
                self.assertIn("2. Lecteur multimédia", html)
                self.assertIn("3. Downloaders", html)

                # Test service accepte une URL/clé inline (avant sauvegarde)
                test_inline = urllib.request.Request(
                    base + "/api/test/service",
                    data=json.dumps({"service": "sonarr", "url": "http://127.0.0.1:1", "api_key": "inline-key"}).encode(),
                    method="POST",
                    headers={"Authorization": auth_hdr, "X-Replicarr-Request": "1", "Content-Type": "application/json"},
                )
                with self.assertRaises(urllib.error.HTTPError) as inline_err:
                    urllib.request.urlopen(test_inline, timeout=5)
                err_body = json.loads(inline_err.exception.read().decode())
                self.assertNotIn("manquante", err_body.get("error", ""))
                self.assertIn("127.0.0.1:1", err_body.get("error", ""))

                # Le dernier résultat de test est persisté dans GET /api/config
                cfg_after = json.loads(
                    urllib.request.urlopen(urllib.request.Request(base + "/api/config", headers={"Authorization": auth_hdr}), timeout=5).read().decode()
                )
                self.assertIsNotNone(cfg_after["sonarr"]["last_check"])
                self.assertFalse(cfg_after["sonarr"]["last_check"]["ok"])

                # Export CSV doublons
                csv_req = urllib.request.Request(base + "/api/duplicates/export?format=csv", headers={"Authorization": auth_hdr})
                csv_body = urllib.request.urlopen(csv_req, timeout=5).read().decode()
                self.assertIn("size_human", csv_body)
            finally:
                server.shutdown()
                server.server_close()
                app.close()

    def test_web_base_path_subpath_support(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            cfg_file = Path(tmp) / "platforms.json"
            cfg_file.write_text(CONFIG_PATH.read_text(encoding="utf-8"), encoding="utf-8")
            env_file = Path(tmp) / ".env"
            env_file.write_text(f"REPLICARR_DATA_DIR={data_dir}\nURL_BASE=/replicarr/\n", encoding="utf-8")

            app = ReplicarrApp(env_path=env_file, config_path=cfg_file)
            self.assertEqual(app.get_settings().web_base_path, "/replicarr")
            server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(app, base_path_override="/replicarr"))
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                base = f"http://127.0.0.1:{port}"
                # HTML accessible sous /replicarr et /replicarr/ et injecte __REPLICARR_BASE__
                for p in ("/replicarr", "/replicarr/", "/"):
                    html = urllib.request.urlopen(base + p, timeout=5).read().decode("utf-8")
                    self.assertIn('window.__REPLICARR_BASE__ = "/replicarr";', html)
                # API accessible avec ET sans préfixe (compatible reverse-proxy avec ou sans StripPrefix)
                for p in ("/replicarr/api/status", "/api/status"):
                    st = json.loads(urllib.request.urlopen(base + p, timeout=5).read().decode("utf-8"))
                    self.assertEqual(st["app"], "Replicarr")
                    self.assertEqual(st["version"], __version__)
            finally:
                server.shutdown()
                server.server_close()
                app.close()

    def test_cli_demo_and_backup_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = save_item_backup(Path(tmp), "run1", {"Id": "x", "Tags": ["A"]})
            self.assertEqual(load_item_backup(p)["Tags"], ["A"])

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = cli_main(["sync", "--demo", "--config", str(CONFIG_PATH), "--tag-prefix", "svod:"])
        self.assertEqual(rc, 0)
        self.assertIn("Replicarr", out.getvalue())
        self.assertIn("JustWatch", out.getvalue())
        self.assertIn("svod:Netflix FR", out.getvalue())


if __name__ == "__main__":
    unittest.main()
