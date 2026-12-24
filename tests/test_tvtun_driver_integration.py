"""Teste de integrare reale pentru `TvTunDriver._scan_finished()`.

Driverul, store-ul, intrarea, itemurile și Monitorul sunt obiecte REALE. Se înlocuiesc doar
operațiile externe (Chrome HTTP, spawn-uri de verificare, logging, Central Sync). Scenariile
execută metoda reală `_scan_finished()` și verifică efectele reale peste starea obiectelor.
"""

from __future__ import annotations

import tempfile
import time
import unittest
from concurrent.futures import Future
from pathlib import Path
from unittest import mock

from central_sync.sources.tvtun import TvtunAdapter
from tvtester.catalog.entries import ST_DEAD, ST_OK, ST_UNKNOWN
from tvtester.catalog.monitor import _iso
from tvtester.catalog.quiet import QuietHours
from tvtester.catalog.tvtun_store import MODE_LIVE, MODE_VOD, TvTunEntry, TvTunStore
from tvtester.settings import Settings
from tvtester.ui.tvtun_driver import ScanSlot, TvTunDriver


class MockApp:
    """Doar ce folosește driverul din aplicație, cu setări/store tipuri reale."""

    def __init__(self, folder: Path) -> None:
        self.settings = Settings()
        self.settings.tvtun_monitor_enabled = True
        self.settings.tvtun_interval_min = 15
        self.settings.recheck_timeout_s = 2.0
        self.settings.monitor_gap_min_s = 1.0
        self.settings.monitor_gap_max_s = 2.0
        self.tvtun = TvTunStore(folder / "tvtun.json")
        self.log_line = mock.Mock()
        self.central_sync = mock.Mock()
        self.browser_state = "ready"
        self.root = mock.Mock()
        self.browser = mock.Mock()
        self.browser.is_alive.return_value = True

    def quiet_hours(self) -> QuietHours:
        return QuietHours()


class MockTab:
    def __init__(self, app) -> None:
        self.app = app
        self.refresh_all_rows = mock.Mock()
        self.refresh_row = mock.Mock()


class DeterministicClock:
    """Ceas controlat: valorile sunt deterministe, nu depind de `time.time()`."""

    def __init__(self, now: float = 1_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class TvTunDriverIntegrationTestCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)

        self.app = MockApp(self.folder)
        self.tab = MockTab(self.app)
        self.driver = TvTunDriver(self.tab)

        # Ceas deterministic pentru Monitor: valorile de next_check/refresh_due sunt predictibile.
        self.clock = DeterministicClock()
        self.driver.monitor.clock = self.clock
        self.driver.monitor.rng = __import__("random").Random(42)   # jitter determinist

        # Cleanup explicit: driver.stop() închide executorul partajat (shutdown(wait=False,
        # cancel_futures=True)). Înregistrat ANE de stopall ca să ruleze cu codul real,
        # iar după tmp.cleanup (LIFO: stopall -> driver.stop -> tmp.cleanup).
        self.addCleanup(self.driver.stop)

        # Operațiile externe nu fac obiectul testului: le înlocuim strict.
        self._patch_spawn_check = mock.patch.object(self.driver, "_spawn_check")
        self._patch_spawn_vod = mock.patch.object(self.driver, "_spawn_vod_checks")
        self.spawn_check = self._patch_spawn_check.start()
        self.spawn_vod = self._patch_spawn_vod.start()
        self.addCleanup(mock.patch.stopall)

    def _entry(self, key: str, url: str, name: str) -> TvTunEntry:
        entry = TvTunEntry(key=key, url=url, name=name)
        self.app.tvtun.entries.append(entry)
        return entry

    def _finish(self, key: str, result, *, manual: bool = False,
                exception=None, cancel: bool = False) -> None:
        """Reproduce exact starea post-`_harvest()`: slotul e eliminat din `driver.slots`
        înainte de apelarea `_scan_finished()`, ca în fluxul real."""
        future: Future = Future()
        if cancel:
            self.assertTrue(future.cancel())
        elif exception is not None:
            future.set_exception(exception)
        else:
            future.set_result(result)
        slot = ScanSlot(future, self.clock(), manual=manual, timeout=60.0)
        # În fluxul real, `_harvest()` elimină slotul din dicționar înainte de a apela
        # `_scan_finished()`. Reproduc această stare: nu lăsăm un slot artificial în `driver.slots`.
        self.driver.slots.pop(key, None)
        self.driver._scan_finished(key, slot)   # metoda REALĂ, cu starea post-harvest

    def payload_channels(self) -> list[dict]:
        """Payload real al sursei tvtun, construit cu `TvtunAdapter` + `PayloadBuilder`."""
        adapter = TvtunAdapter(self.app.tvtun)
        now = time.time()
        from datetime import datetime, timezone
        dt = datetime.fromtimestamp(now, tz=timezone.utc)
        return adapter.build_payload(dt, dt).get("channels", [])


# ---------- Scenariul A: LIVE HTTPS valid ----------

class TestLiveHttps(TvTunDriverIntegrationTestCase):
    def test_live_https_syncs_once(self):
        entry = self._entry("a", "https://tvtun.com/canal/?url=a", "A")
        self._finish("a", {
            "mode": MODE_LIVE,
            "live_url": "https://cdn.example/a.m3u8",
            "live_referer": "https://tvtun.com/",
            "channel_name": "A",
        })

        self.assertEqual(entry.mode, MODE_LIVE)
        self.assertEqual(entry.live_url, "https://cdn.example/a.m3u8")
        self.assertEqual(entry.live_referer, "https://tvtun.com/")
        self.assertTrue(entry.last_scan, "ultima scanare e marcată")
        # Verificarea HTTP e asincronă: starea rămâne ST_UNKNOWN, nu ST_OK imediat.
        self.assertEqual(entry.status, ST_UNKNOWN)

        self.spawn_check.assert_called_once_with(entry)
        self.app.central_sync.sync_source.assert_called_once_with("tvtun")


# ---------- Scenariul B: LIVE HTTP valid ----------

class TestLiveHttp(TvTunDriverIntegrationTestCase):
    def test_live_http_syncs_once(self):
        entry = self._entry("b", "https://tvtun.com/canal/?url=b", "B")
        self._finish("b", {
            "mode": MODE_LIVE,
            "live_url": "http://cdn.example/b.m3u8",
            "channel_name": "B",
        })

        self.assertEqual(entry.live_url, "http://cdn.example/b.m3u8")
        self.app.central_sync.sync_source.assert_called_once_with("tvtun")


# ---------- Scenariul C: LIVE URL invalid ----------

class TestLiveInvalidUrl(TvTunDriverIntegrationTestCase):
    def test_invalid_url_not_published_but_channel_stays_known(self):
        entry = self._entry("c", "https://tvtun.com/canal/?url=c", "C")
        self._finish("c", {
            "mode": MODE_LIVE,
            "live_url": "not-a-url",
            "channel_name": "C",
        })

        # URL-ul invalid rămâne în starea locală (nu se «curăță» pe ascuns).
        self.assertEqual(entry.live_url, "not-a-url")

        # Canalul LIVE rămâne cunoscut catalogului (snapshot complet: dacă ar lipsi, ar fi
        # marcat «missing» și nu ar mai putea fi cerut prin /api/scanner/wanted), dar
        # URL-ul invalid NU se publică: canalul pleacă cu streams=[].
        channels = self.payload_channels()
        self.assertEqual([c["source_channel_key"] for c in channels], ["c"])
        self.assertEqual(channels[0]["streams"], [],
                         "URL-ul invalid nu trebuie publicat în catalogul central")

        # Starea canalului s-a schimbat => se declanșează o sincronizare (coalescing-ul și
        # fereastra de 60 s din serviciu decid când pleacă efectiv).
        self.app.central_sync.sync_source.assert_called_once_with("tvtun")


# ---------- Scenariul D: VOD cu programe ----------

class TestVodProgrammes(TvTunDriverIntegrationTestCase):
    def test_vod_resolves_items_and_syncs(self):
        entry = self._entry("d", "https://tvtun.com/canal/?url=d", "D")
        self._finish("d", {
            "mode": MODE_VOD,
            "vod": [
                {"prog_id": "p1", "title": "Film 1", "stream_url": "https://cdn/d/1.m3u8",
                 "referer": "https://tvtun.com/"},
                {"prog_id": "p2", "title": "Film 2"},
            ],
            "channel_name": "D",
        })

        self.assertEqual(entry.mode, MODE_VOD)
        self.assertEqual(len(entry.items), 2)
        by = {i.prog_id: i for i in entry.items}
        self.assertEqual(by["p1"].stream_url, "https://cdn/d/1.m3u8")
        self.assertEqual(by["p1"].referer, "https://tvtun.com/")
        self.assertTrue(by["p1"].resolved_at, "streamul rezolvat e marcat ca rezolvat")
        self.assertEqual(by["p2"].stream_url, "")
        # VOD cu programe: starea canalului devine ST_OK, iar planificarea se reia.
        self.assertEqual(entry.status, ST_OK)
        # Se pornesc verificări HTTP doar pentru item-urile cu stream rezolvat.
        self.spawn_vod.assert_called_once()
        # Orice schimbare de stare declanșează sync (un canal LIVE→VOD dispare din snapshot).
        self.app.central_sync.sync_source.assert_called_once_with("tvtun")


# ---------- Scenariul E: scanare eșuată (automată) ----------

class TestFailedScan(TvTunDriverIntegrationTestCase):
    def test_failed_automatic_scan_marks_dead_and_schedules_retry(self):
        entry = self._entry("e", "https://tvtun.com/canal/?url=e", "E")
        # O captură automată începe: Monitor crește attempts și goliște refresh_due.
        self.driver.monitor.mark_capture_started("e", entry)
        self.assertEqual(entry.attempts, 1)
        self.assertEqual(entry.refresh_due, "")

        self._finish("e", None, exception=RuntimeError("engine a căzut"))

        # Efectele reale de eșec: starea ST_DEAD + detaliul + planificarea retry-ului.
        self.assertEqual(entry.status, ST_DEAD)
        self.assertIn("engine a căzut", entry.detail)
        self.assertTrue(entry.last_check, "ultima verificare e marcată")
        # Prima avarie: «outage» -> refresh_due e programat, next_check e golit.
        self.assertTrue(entry.refresh_due, "reîncercarea e programată")
        self.assertEqual(entry.next_check, "")
        # Încercarea e păstrată (nu e o anulare).
        self.assertEqual(entry.attempts, 1)
        # Eșecul schimbă starea canalului (ST_DEAD): catalogul trebuie să afle, ca să nu mai
        # servească un stream mort. Coalescing-ul și fereastra de 60 s din serviciu decid când pleacă.
        self.app.central_sync.sync_source.assert_called_once_with("tvtun")


# ---------- Scenariul F: Future anulat ----------

class TestCancelledFuture(TvTunDriverIntegrationTestCase):
    def test_cancelled_automatic_capture_rolls_back_attempt(self):
        entry = self._entry("f", "https://tvtun.com/canal/?url=f", "F")
        self.driver.monitor.mark_capture_started("f", entry)
        self.assertIn("f", self.driver.monitor.inflight)
        self.assertEqual(entry.attempts, 1)

        self._finish("f", None, cancel=True)

        # Anularea automată apasă `Monitor.abort_capture()`:
        # - canalul iese din `inflight`;
        # - încercarea se restituie (attempts - 1);
        # - `refresh_due` e repus pentru a relua când se reactivează.
        self.assertNotIn("f", self.driver.monitor.inflight)
        self.assertEqual(entry.attempts, 0)
        self.assertEqual(entry.refresh_due, _iso(self.clock()))
        # Nu se aplică niciun rezultat (n-a existat) și nu se sincronizează.
        self.assertEqual(entry.last_scan, "")
        self.app.central_sync.sync_source.assert_not_called()

    def test_cancelled_manual_capture_does_not_roll_back(self):
        entry = self._entry("fm", "https://tvtun.com/canal/?url=fm", "FM")
        # O scanare manuală nu numără încercare (mark_capture_started nu e apelat).
        self.assertNotIn("fm", self.driver.monitor.inflight)
        self.assertEqual(entry.attempts, 0)

        self._finish("fm", None, cancel=True, manual=True)

        # Anularea manuală: nu se aplică rollback-ul automat, nu se sincronizează,
        # și starea de planificare rămâne neschimbată.
        self.assertEqual(entry.attempts, 0)
        self.assertEqual(entry.refresh_due, "")
        self.assertEqual(entry.last_scan, "")
        self.app.central_sync.sync_source.assert_not_called()


if __name__ == "__main__":
    unittest.main()
