"""Teste pentru polling-ul cozei de «wanted» (Pas 8).

- `WantedPoller` (bucla de polling, backoff la eroare, reset la succes).
- `_apply_wanted_channel` din `CentralSyncService` (forțarea reîmprospătării
  PRIORITARĂ prin mecanismul existent al monitorului, fără duplicarea capturi).
- Integrare: serviciul activează/deactivează polling-ul prin env var.
"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("TVTESTER_HOME", tempfile.mkdtemp(prefix="tvtester-test-"))

from central_sync.integration.service import CentralSyncService
from central_sync.integration.wanted import WantedPoller
from central_sync.client import CentralSyncClient, SyncConfig, HTTPError
from central_sync.tests.test_integration import FakeApp, CANALE, TVTUN, WAIT, join_workers
from tvtester.catalog.entries import CatalogEntry, StreamRecord, RECHECK_OFF, ST_OK

WANTED_SECONDS_ENV = "TVTESTER_CENTRAL_WANTED_SECONDS"
API_ENV = CentralSyncService.ENV_API_URL
TOKEN_ENV = CentralSyncService.ENV_BEARER_TOKEN


def _mk_service(folder: Path, wanted_env: str = "") -> CentralSyncService:
    app = FakeApp(folder)
    app.add_canale_channel("ch1", "https://cdn.example/ch1.m3u8")
    app.add_tvtun_live("tv1", "https://cdn.example/tv1.m3u8")

    env = {API_ENV: "http://127.0.0.1:8080", TOKEN_ENV: "token"}
    if wanted_env != "":
        env[WANTED_SECONDS_ENV] = wanted_env
    else:
        env.pop(WANTED_SECONDS_ENV, None)
    with mock.patch.dict(os.environ, env, clear=True):
        service = CentralSyncService(app)
    return app, service


class TestApplyWantedChannel(unittest.TestCase):
    """_apply_wanted_channel forțează reîmprospătarea pentru canalele cunoscute active."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.app, self.service = _mk_service(Path(tmp.name), wanted_env="0")
        self.addCleanup(self._join)

    def _join(self) -> None:
        self.service.mark_closing()
        join_workers(self.service)

    def test_canale_known_active_forces_refresh(self):
        key = "ch1"
        record = self.app.streams.get(key)
        assert record is not None
        self.assertFalse(record.refresh_due)

        ok = self.service._apply_wanted_channel(CANALE, key, "2026-01-01T00:00:00Z")
        self.assertTrue(ok)
        self.assertEqual(record.refresh_due, "2026-01-01T00:00:00Z")
        self.assertEqual(record.next_check, "2026-01-01T00:00:00Z")

    def test_canale_unknown_key_returns_false(self):
        ok = self.service._apply_wanted_channel(CANALE, "does-not-exist", "now")
        self.assertFalse(ok)

    def test_canale_disabled_not_forced(self):
        key = "ch1"
        self.app.catalog.get(key).enabled = False
        ok = self.service._apply_wanted_channel(CANALE, key, "now")
        self.assertFalse(ok)

    def test_canale_recheck_off_not_forced(self):
        key = "ch1"
        self.app.catalog.get(key).recheck_min = RECHECK_OFF
        ok = self.service._apply_wanted_channel(CANALE, key, "now")
        self.assertFalse(ok)

    def test_tvtun_live_active_forces_refresh(self):
        key = "tv1"
        entry = self.app.tvtun.get(key)
        assert entry is not None
        entry.mode = "LIVE"
        self.assertFalse(entry.refresh_due)

        ok = self.service._apply_wanted_channel(TVTUN, key, "2026-01-01T00:00:00Z")
        self.assertTrue(ok)
        self.assertEqual(entry.refresh_due, "2026-01-01T00:00:00Z")

    def test_tvtun_vod_not_forced(self):
        key = "tv1"
        self.app.tvtun.get(key).mode = "VOD"
        ok = self.service._apply_wanted_channel(TVTUN, key, "now")
        self.assertFalse(ok)

    def test_tvtun_recheck_off_not_forced(self):
        key = "tv1"
        entry = self.app.tvtun.get(key)
        entry.mode = "LIVE"
        entry.recheck_min = RECHECK_OFF
        ok = self.service._apply_wanted_channel(TVTUN, key, "now")
        self.assertFalse(ok)

    def test_unknown_source_returns_false(self):
        ok = self.service._apply_wanted_channel("unknown_source", "ch1", "now")
        self.assertFalse(ok)


class TestWantedPollerEnvGating(unittest.TestCase):
    """Serviciul activează/deactivează polling-ul în funcție de env var."""

    def _make(self, wanted_env: str) -> CentralSyncService:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        _app, service = _mk_service(Path(tmp.name), wanted_env=wanted_env)
        self.addCleanup(service.stop_wanted_polling)
        self.addCleanup(service.mark_closing)
        return service

    def test_default_env_starts_polling(self):
        service = self._make("")
        self.assertIsNotNone(service._wanted_poller)
        self.assertTrue(service._wanted_poller.running)

    def test_zero_disables_polling(self):
        service = self._make("0")
        self.assertIsNone(service._wanted_poller)

    def test_custom_interval_respected(self):
        service = self._make("45")
        self.assertEqual(service._wanted_seconds, 45.0)
        self.assertIsNotNone(service._wanted_poller)

    def test_invalid_value_disables(self):
        service = self._make("abc")
        self.assertEqual(service._wanted_seconds, 0.0)
        self.assertIsNone(service._wanted_poller)

    def test_env_missing_means_default_30(self):
        service = self._make("")
        self.assertEqual(service._wanted_seconds, 30.0)


class TestWantedPollerCore(unittest.TestCase):
    """Logica buclei de polling: fetch, apply, backoff la eroare."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.applied: list[str] = []

        def apply(source, key, now):
            # Echipil doar sursele cunoscute (ca în `_apply_wanted_channel` real).
            if source not in ("canale_tv_net", "tvtun"):
                return False
            self.applied.append(f"{source}/{key}")
            return True

        client = CentralSyncClient(SyncConfig("http://127.0.0.1:8080", "token"))
        self.poller = WantedPoller(client=client, apply_wanted=apply, interval_s=1.0)

    def test_poll_once_applies_channels(self):
        # Instrumentăm fetch-ul ca să întoarcă o coadă cu 2 canale.
        self.poller._fetch_wanted = lambda: {
            "status": "ok",
            "channels": [
                {"source": "canale_tv_net", "source_channel_key": "ch1"},
                {"source": "tvtun", "source_channel_key": "tv1"},
                {"source": "unknown", "source_channel_key": "xx"},
            ],
        }
        self.poller._poll_once()
        self.assertEqual(self.applied, ["canale_tv_net/ch1", "tvtun/tv1"])
        self.assertEqual(self.poller._current_backoff_s, 0.0)

    def test_poll_once_4xx_no_backoff(self):
        self.poller._fetch_wanted = lambda: (_ for _ in ()).throw(HTTPError(404, "not found"))
        self.poller._poll_once()
        # 4xx nu backoff-uită la intervalul normal (backoff 0 = interval normal).
        self.assertEqual(self.poller._current_backoff_s, 0.0)
        self.assertEqual(self.applied, [])

    def test_poll_once_5xx_backs_off(self):
        self.poller._fetch_wanted = lambda: (_ for _ in ()).throw(HTTPError(503, "busy"))
        self.poller._poll_once()
        self.assertGreater(self.poller._current_backoff_s, 0.0)

    def test_poll_once_timeout_backs_off(self):
        self.poller._fetch_wanted = lambda: (_ for _ in ()).throw(TimeoutError("timeout"))
        self.poller._poll_once()
        self.assertGreater(self.poller._current_backoff_s, 0.0)

    def test_backoff_caps_at_max(self):
        self.poller._current_backoff_s = 100000.0
        self.poller._fetch_wanted = lambda: (_ for _ in ()).throw(ConnectionError("down"))
        self.poller._poll_once()
        from central_sync.integration.wanted import MAX_BACKOFF_S
        self.assertEqual(self.poller._current_backoff_s, MAX_BACKOFF_S)

    def test_empty_wanted_queue_no_apply(self):
        self.poller._fetch_wanted = lambda: {"status": "ok", "channels": []}
        self.poller._poll_once()
        self.assertEqual(self.applied, [])

    def test_logs_drained(self):
        self.poller._fetch_wanted = lambda: (_ for _ in ()).throw(HTTPError(503, "busy"))
        self.poller._poll_once()
        logs = self.poller.drain_logs()
        self.assertTrue(any("503" in msg for _lvl, msg in logs))

    def test_invalid_interval_rejected(self):
        with self.assertRaises(ValueError):
            WantedPoller(CentralSyncClient(SyncConfig("http://127.0.0.1", "t")), lambda s, k, n: True, interval_s=0)

    def test_start_stop_idempotent(self):
        self.poller.start()
        self.assertTrue(self.poller.running)
        self.poller.start()  # a doua start e no-op
        self.assertTrue(self.poller.running)
        self.poller.stop()
        self.assertFalse(self.poller.running)


if __name__ == "__main__":
    unittest.main()
