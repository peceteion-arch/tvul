"""Teste pentru retry cu backoff (Pas 6) și triggerele noi de sync (Pas 5).

- Retry: Timeout/Connection/5xx → până la 3 încercări cu backoff exponențial + jitter.
- 4xx → fără retry, log clar fără corp.
- Trigger: monitor (canale_tv_net) și eșec/succes refresh TvTun declanșează sync.
- Coalescing minim 60s între două sync-uri ale aceleiași surse.
- Sync periodic de siguranță la ~10 min.
"""

from __future__ import annotations

import os
import tempfile
import time
import threading
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("TVTESTER_HOME", tempfile.mkdtemp(prefix="tvtester-test-"))

from central_sync.client import CentralSyncClient, SyncConfig, HTTPError
from central_sync.integration.service import CentralSyncService
from central_sync.tests.test_integration import FakeApp, CANALE, TVTUN, WAIT, join_workers

import httpx


class RetryTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.app = FakeApp(Path(self.tmp.name))
        self.app.add_canale_channel("ch1", "https://cdn.example/ch1.m3u8")
        self.app.add_tvtun_live("tv1", "https://cdn.example/tv1.m3u8")
        self.attempts = 0
        self._sends: list[dict] = []

        env = {CentralSyncService.ENV_API_URL: "https://api.example",
               CentralSyncService.ENV_BEARER_TOKEN: "token"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.service = CentralSyncService(self.app)
        self._instrument()
        self.addCleanup(self._join)

    def _instrument(self) -> None:
        self.attempts = 0

        def instrumented(payload: dict) -> dict:
            self.attempts += 1
            self._sends.append(payload)
            if self._next_outcome is None:
                return {}
            exc = self._next_outcome
            self._next_outcome = None
            if isinstance(exc, Exception):
                raise exc
            return {}

        # Default: fără excepție.
        self._next_outcome: Exception | None = None
        self.service._client.send_sync_payload = instrumented

    def _join(self) -> None:
        self.service.mark_closing()
        join_workers(self.service)

    def run_sync(self, source: str = CANALE) -> None:
        self.service.sync_source(source)
        join_workers(self.service)


class TestRetryBehavior(RetryTestBase):

    def test_4xx_no_retry(self):
        """Un 4xx se loghează clar și NU se reîncearcă."""
        self._next_outcome = HTTPError(400, "Bad request")
        self.run_sync(CANALE)
        self.assertEqual(self.attempts, 1, "4xx nu se reîncearcă")
        logs = self.service.drain_logs()
        self.assertTrue(any("400" in msg and "fără retry" in msg for _, msg in logs),
                        f"log 4xx lipsă: {logs}")

    def test_timeout_retries_until_success(self):
        """Un timeout urmat de succes → 2 incercari, a doua reușită."""
        self._next_outcome = TimeoutError("timeout")
        # Prima runda: TimeoutError; a doua: succes (folosim un instrument mai complex)
        outcomes = [TimeoutError("timeout"), None]
        state = {"i": 0}

        def instrumented(payload: dict) -> dict:
            state["i"] += 1
            exc = outcomes[min(state["i"] - 1, len(outcomes) - 1)]
            if isinstance(exc, Exception):
                raise exc
            return {}

        self.service._client.send_sync_payload = instrumented
        self.service._last_sync_completed_at.clear()
        self.run_sync(CANALE)
        self.assertEqual(state["i"], 2, "s-au făcut 2 incercari")
        logs = self.service.drain_logs()
        self.assertTrue(any("finalizată" in msg for _, msg in logs),
                        f"log de succes lipsă: {logs}")

    def test_5xx_retries_up_to_max(self):
        """Trei 5xx la rând → toți MAX_ATTEMPTS, log de eșec final."""
        state = {"i": 0}

        def instrumented(payload: dict) -> dict:
            state["i"] += 1
            raise HTTPError(500, "Server error")

        self.service._client.send_sync_payload = instrumented
        self.service._last_sync_completed_at.clear()
        # Pentru viteza testului, micșorăm delay-ul de retry.
        old_base = self.service.RETRY_BASE_DELAY_S
        old_mult = self.service.RETRY_MULTIPLIER
        self.service.RETRY_BASE_DELAY_S = 0.01
        self.service.RETRY_MULTIPLIER = 1.0
        try:
            self.run_sync(CANALE)
        finally:
            self.service.RETRY_BASE_DELAY_S = old_base
            self.service.RETRY_MULTIPLIER = old_mult
        self.assertEqual(state["i"], self.service.MAX_ATTEMPTS,
                         "s-a reîncercat de MAX_ATTEMPTS ori")
        logs = self.service.drain_logs()
        self.assertTrue(any("toate" in msg and "încercări" in msg for _, msg in logs),
                        f"log de eșec final lipsă: {logs}")

    def test_no_persistent_queue_rebuilds_on_next_trigger(self):
        """După un eșec complet, un nou trigger reconstruiește payloadul din starea locală."""
        state = {"i": 0}

        def instrumented(payload: dict) -> dict:
            state["i"] += 1
            if state["i"] <= self.service.MAX_ATTEMPTS:
                raise HTTPError(503, "Service Unavailable")
            return {}

        self.service._client.send_sync_payload = instrumented
        self.service._last_sync_completed_at.clear()
        old_base = self.service.RETRY_BASE_DELAY_S
        old_mult = self.service.RETRY_MULTIPLIER
        self.service.RETRY_BASE_DELAY_S = 0.01
        self.service.RETRY_MULTIPLIER = 1.0
        try:
            self.run_sync(CANALE)   # primul trigger: eșuează la 3 retry
            self.service._last_sync_completed_at.clear()  # resetăm rate limit ca al doilea trigger să meargă
            self.run_sync(CANALE)    # al doilea trigger: reconstruiește din starea locală
        finally:
            self.service.RETRY_BASE_DELAY_S = old_base
            self.service.RETRY_MULTIPLIER = old_mult
        # 3 (primul trigger) + 1 (al doilea, reușită imediată) = 4 incercari totale
        self.assertEqual(state["i"], 4, "al doilea trigger a reconstruit payloadul")


class TestRateLimiting(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.app = FakeApp(Path(self.tmp.name))
        self.app.add_canale_channel("ch1", "https://cdn.example/ch1.m3u8")
        self.app.add_tvtun_live("tv1", "https://cdn.example/tv1.m3u8")
        self._sends: list[dict] = []

        env = {CentralSyncService.ENV_API_URL: "https://api.example",
               CentralSyncService.ENV_BEARER_TOKEN: "token"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.service = CentralSyncService(self.app)

        def instrumented(payload: dict) -> dict:
            self._sends.append(payload)
            return {}

        self.service._client.send_sync_payload = instrumented
        self.addCleanup(self._join)

    def _join(self) -> None:
        self.service.mark_closing()
        join_workers(self.service)

    def _wait_for(self, predicate, timeout: float = 5.0) -> bool:
        import time as _t
        deadline = _t.monotonic() + timeout
        while _t.monotonic() < deadline:
            if predicate():
                return True
            _t.sleep(0.02)
        return predicate()

    def test_second_trigger_within_interval_is_deferred_not_lost(self):
        """Un trigger venit prea devreme nu se pierde: rulează la sfârșitul ferestrei."""
        self.service.MIN_SYNC_INTERVAL_S = 0.4
        self.service.sync_source(CANALE)
        join_workers(self.service)
        self.assertEqual(len(self._sends), 1)

        self.service.sync_source(CANALE)         # imediat după: în fereastră
        join_workers(self.service)
        self.assertEqual(len(self._sends), 1, "nu se trimite imediat (rate-limiting)")

        self.assertTrue(self._wait_for(lambda: len(self._sends) == 2),
                        "triggerul amânat trebuie să ruleze după fereastră")

    def test_burst_of_triggers_coalesces_into_one_deferred_sync(self):
        self.service.MIN_SYNC_INTERVAL_S = 0.4
        self.service.sync_source(CANALE)
        join_workers(self.service)
        for _ in range(10):
            self.service.sync_source(CANALE)
        self.assertTrue(self._wait_for(lambda: len(self._sends) == 2))
        import time as _t
        _t.sleep(0.7)                            # niciun alt sync nu mai e programat
        join_workers(self.service)
        self.assertEqual(len(self._sends), 2, "10 triggere în fereastră = o singură trimitere amânată")

    def test_deferred_sync_sends_the_latest_local_state(self):
        """Starea se citește la rulare, nu la momentul triggerului."""
        self.service.MIN_SYNC_INTERVAL_S = 0.4
        self.service.sync_source(CANALE)
        join_workers(self.service)

        self.app.streams.get("ch1").status = "dead"
        self.service.sync_source(CANALE)
        self.assertTrue(self._wait_for(lambda: len(self._sends) == 2))
        stream = self._sends[1]["channels"][0]["streams"][0]
        self.assertEqual(stream["status"], "dead")

    def test_mark_closing_cancels_deferred_sync(self):
        self.service.MIN_SYNC_INTERVAL_S = 0.3
        self.service.sync_source(CANALE)
        join_workers(self.service)
        self.service.sync_source(CANALE)         # amânat
        self.service.mark_closing()
        import time as _t
        _t.sleep(0.6)
        self.assertEqual(len(self._sends), 1, "după închidere nu mai pleacă nimic")
        self.assertEqual(self.service._deferred_timers, {})

    def test_trigger_after_interval_runs_immediately(self):
        """După fereastră, un trigger nou rulează imediat (fără amânare)."""
        self.service.sync_source(CANALE)
        join_workers(self.service)
        self.assertEqual(len(self._sends), 1)

        last = self.service._last_sync_completed_at[CANALE]
        self.service._last_sync_completed_at[CANALE] = last - self.service.MIN_SYNC_INTERVAL_S - 1

        self.service.sync_source(CANALE)
        join_workers(self.service)
        self.assertEqual(len(self._sends), 2)
        self.assertEqual(self.service._deferred_timers, {})


class TestPeriodicSync(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.app = FakeApp(Path(self.tmp.name))
        self.app.add_canale_channel("ch1", "https://cdn.example/ch1.m3u8")
        self._sends: list[dict] = []

        env = {CentralSyncService.ENV_API_URL: "https://api.example",
               CentralSyncService.ENV_BEARER_TOKEN: "token"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.service = CentralSyncService(self.app)

        def instrumented(payload: dict) -> dict:
            self._sends.append(payload)
            return {}

        self.service._client.send_sync_payload = instrumented
        self.addCleanup(self._join)

    def _join(self) -> None:
        self.service.stop_periodic_sync()
        self.service.mark_closing()
        join_workers(self.service)

    def test_periodic_starts_and_fires(self):
        """La pornire, timerul periodic se lansează; la interval, trimite pentru fiecare sursă."""
        # Micșorăm intervalul pentru test.
        self.service.PERIODIC_SYNC_INTERVAL_S = 0.05
        self.service.start_periodic_sync()
        self.assertIsNotNone(self.service._periodic_thread)
        self.assertTrue(self.service._periodic_thread.is_alive())

        # Așteptăm ~100ms + o execuție.
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and len(self._sends) < 2:
            time.sleep(0.02)
        self.assertGreaterEqual(len(self._sends), 1, "periodic sync nu a trimis")
        keys = {p["source"]["key"] for p in self._sends}
        self.assertEqual(keys, {CANALE, TVTUN}, "periodic sync trimite pentru fiecare sursă")

    def test_periodic_noop_when_disabled(self):
        """Fără env setate, periodic sync nu pornește."""
        self.service._enabled = False
        self.service._registry = None
        self.service.start_periodic_sync()
        self.assertIsNone(self.service._periodic_thread, "periodic sync nu trebuie pornit când e dezactivat")


class TestMonitorTriggers(unittest.TestCase):
    """Triggerul din monitor_driver / tvtun_driver declanșează sync_source pe canalul corect."""

    def test_monitor_driver_on_check_result_triggers_sync(self):
        from tvtester.ui.monitor_driver import MonitorDriver
        from tvtester.catalog.store import Catalog, StreamStore
        from tvtester.catalog.entries import CatalogEntry, ST_DEAD

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        folder = Path(tmp.name)

        app = mock.Mock()
        app.catalog = Catalog(folder / "channels.json", default_path=folder / "none.json")
        app.streams = StreamStore(folder / "streams.json", seed_path=folder / "none.json")
        app.central_sync = mock.Mock()
        # MonitorDriver.enabled e o property bazată pe settings.monitor_enabled
        from tvtester.settings import Settings
        app.settings = Settings()
        app.settings.monitor_enabled = True
        app.quiet_hours = lambda: None

        entry = CatalogEntry(key="ch1", source_label="S", label="L", embed_url="https://x")
        app.catalog.entries.append(entry)
        app.streams.set_found("ch1", "https://cdn.example/x.m3u8")

        class FakeTab:
            def __init__(self, app_):
                self.app = app_
                self.monitor_info_var = mock.Mock()
                self.update_monitor_column = mock.Mock()
                self.refresh_row = mock.Mock()
                self.recheck_running = lambda: False
                def manual_refresh_running(self):
                    return False

        tab = FakeTab(app)
        driver = MonitorDriver(tab)

        from tvtester.recheck import CheckResult
        driver.on_check_result("ch1", CheckResult(status=ST_DEAD, detail="dead"))

        app.central_sync.sync_source.assert_called_once_with("canale_tv_net")

    def test_tvtun_driver_failure_triggers_sync(self):
        from tvtester.ui.tvtun_driver import TvTunDriver, ScanSlot
        from tvtester.catalog.tvtun_store import TvTunStore, MODE_LIVE
        from concurrent.futures import Future
        import time as _time
        from tvtester.settings import Settings

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        folder = Path(tmp.name)

        app = mock.Mock()
        app.tvtun = TvTunStore(folder / "tvtun.json")
        app.central_sync = mock.Mock()
        app.settings = Settings()
        app.settings.tvtun_monitor_enabled = True
        app.settings.tvtun_interval_min = 60
        app.settings.monitor_max_attempts = 3
        app.quiet_hours = lambda: None
        app.browser_state = "ready"

        class FakeTab:
            def __init__(self, app_):
                self.app = app_
                self.monitor_info_var = mock.Mock()
                self.refresh_row = mock.Mock()

        tab = FakeTab(app)
        driver = TvTunDriver(tab)

        entry = app.tvtun.add("https://tvtun.com/canal/?url=tv1")
        entry.mode = MODE_LIVE

        # Eșec de scanare → declanșează sync
        future: Future = Future()
        future.set_result({"reason": "nimic", "mode": "LIVE", "live_url": ""})
        slot = ScanSlot(future, _time.time(), manual=False, timeout=60)
        driver.slots[entry.key] = slot
        driver._scan_finished(entry.key, slot)
        app.central_sync.sync_source.assert_called_once_with("tvtun")


if __name__ == "__main__":
    unittest.main()
