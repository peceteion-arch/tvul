"""`TvTunDriver._scan_finished()` și declanșarea sincronizării centrale.

Driverul, `Monitor`-ul, `Settings`-ul, `TvTunStore`-ul și `TvTunEntry` sunt cele REALE. Se înlocuiesc
doar operațiile externe care nu fac obiectul testului: verificările HTTP pornite după scanare
(`_spawn_check`, `_spawn_vod_checks`), tabul (`refresh_row`) și serviciul central (`sync_source`).
Rezultatul scanării vine dintr-un `Future` controlat de test.
"""

from __future__ import annotations

import os
import tempfile
import time
import unittest
from concurrent.futures import Future
from pathlib import Path
from unittest import mock

os.environ.setdefault("TVTESTER_HOME", tempfile.mkdtemp(prefix="tvtester-test-"))

from tvtester.catalog.quiet import QuietHours  # noqa: E402
from tvtester.catalog.tvtun_store import MODE_LIVE, MODE_VOD, TvTunEntry, TvTunStore  # noqa: E402
from tvtester.settings import Settings  # noqa: E402
from tvtester.ui.tvtun_driver import ScanSlot, TvTunDriver  # noqa: E402

KEY = "live1"


class StubApp:
    """Doar ce folosește driverul din aplicație (tipuri reale pentru setări, store, pauză orară)."""

    def __init__(self, folder: Path) -> None:
        self.settings = Settings()
        self.settings.recheck_workers = 2
        self.settings.recheck_timeout_s = 5.0
        self.settings.monitor_gap_min_s = self.settings.monitor_gap_max_s = 3
        self.settings.tvtun_monitor_enabled = True
        self.tvtun = TvTunStore(folder / "tvtun.json")
        self.log_line = mock.Mock()
        self.central_sync = mock.Mock()

    def quiet_hours(self) -> QuietHours:
        return QuietHours()


class TvTunScanFinishedBase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.app = StubApp(Path(tmp.name))
        self.tab = mock.Mock()
        self.tab.app = self.app
        self.driver = TvTunDriver(self.tab)          # __init__ real
        self.addCleanup(self.driver.stop)

        # Operațiile externe (HTTP, pornite DUPĂ ce rezultatul a fost aplicat) nu fac obiectul testului.
        self.spawn_check = mock.patch.object(self.driver, "_spawn_check").start()
        self.spawn_vod = mock.patch.object(self.driver, "_spawn_vod_checks").start()
        self.addCleanup(mock.patch.stopall)

        self.entry = TvTunEntry(key=KEY, url="https://tvtun.com/canal/?url=live1", name="Live 1")
        self.app.tvtun.entries.append(self.entry)

    @property
    def sync(self) -> mock.Mock:
        return self.app.central_sync.sync_source

    def finish(self, result=None, *, manual=False, cancel=False, exception=None) -> ScanSlot:
        future: Future = Future()
        if cancel:
            self.assertTrue(future.cancel())
        elif exception is not None:
            future.set_exception(exception)
        else:
            future.set_result(result)
        slot = ScanSlot(future, time.time(), manual=manual, timeout=60)
        self.driver.slots[KEY] = slot
        self.driver._scan_finished(KEY, slot)
        return slot


class TestLiveScans(TvTunScanFinishedBase):

    @staticmethod
    def live(url: str) -> dict:
        return {"reason": "", "channel_name": "Live 1", "mode": "LIVE", "now_title": "",
                "now_time": "", "live_url": url, "live_referer": "https://tvtun.com/", "vod": []}

    def test_live_https_valid_syncs_once_after_entry_is_updated(self):
        seen: list[tuple[str, str]] = []
        self.sync.side_effect = lambda key: seen.append((key, self.entry.live_url))

        self.finish(self.live("https://cdn.example/live.m3u8"))

        self.sync.assert_called_once_with("tvtun")
        self.assertEqual(seen, [("tvtun", "https://cdn.example/live.m3u8")],
                         "sincronizarea trebuie să vadă deja datele noi")
        self.assertEqual(self.entry.mode, MODE_LIVE)
        self.spawn_check.assert_called_once_with(self.entry)   # verificarea HTTP a pornit
        self.tab.refresh_row.assert_called_once_with(KEY)

    def test_live_http_valid_syncs_once(self):
        self.finish(self.live("http://cdn.example/live.m3u8"))
        self.sync.assert_called_once_with("tvtun")

    def test_live_invalid_url_still_syncs(self):
        # Pas 5: orice eșec/succes de refresh declanșează sync (starea canalului s-a schibat).
        # Încă se declanșează sync_source; serverul va marca canalul missing dacă e cazul.
        self.finish(self.live("ftp://cdn.example/live.m3u8"))
        self.sync.assert_called_once_with("tvtun")
        self.assertEqual(self.entry.live_url, "ftp://cdn.example/live.m3u8")

    def test_live_url_without_host_still_syncs(self):
        self.finish(self.live("https:///live.m3u8"))
        self.sync.assert_called_once_with("tvtun")

    def test_manual_live_scan_also_syncs(self):
        self.finish(self.live("https://cdn.example/live.m3u8"), manual=True)
        self.sync.assert_called_once_with("tvtun")


class TestNonSyncingOutcomes(TvTunScanFinishedBase):

    def test_vod_with_programmes_still_syncs(self):
        # Pas 5: orice schimbare de stare (VOD, LIVE, eșec) declanșează sync.
        result = {"reason": "", "channel_name": "Live 1", "mode": "VOD", "now_title": "", "now_time": "",
                  "live_url": "", "live_referer": "",
                  "vod": [{"prog_id": "p1", "title": "Program", "stream_url": "https://cdn.example/p1.m3u8"}]}

        self.finish(result)

        self.sync.assert_called_once_with("tvtun")
        self.assertEqual(self.entry.mode, MODE_VOD)
        self.assertEqual([i.prog_id for i in self.entry.items], ["p1"])
        self.spawn_vod.assert_called_once()           # ramura VOD reală a rulat
        self.spawn_check.assert_not_called()

    def test_failed_result_still_syncs(self):
        # Pas 5: eșecul refresh-ului TVTun declanșează tot sync (starea canalului s-a schibat).
        result = {"reason": "ceva n-a mers", "mode": "LIVE", "live_url": "", "vod": []}

        self.finish(result)

        self.sync.assert_called_once_with("tvtun")
        self.assertEqual(self.entry.status, "dead")
        self.assertEqual(self.entry.detail, "ceva n-a mers")
        self.tab.refresh_row.assert_called_once_with(KEY)

    def test_exception_in_future_still_syncs(self):
        self.finish(exception=RuntimeError("engine căzut"))
        self.sync.assert_called_once_with("tvtun")
        self.assertIn("engine căzut", self.entry.detail)

    def test_cancelled_scan_does_not_sync(self):
        self.finish(cancel=True)
        self.sync.assert_not_called()
        self.spawn_check.assert_not_called()
        self.tab.refresh_row.assert_not_called()

    def test_unknown_entry_does_not_sync(self):
        self.app.tvtun.entries.clear()
        future: Future = Future()
        future.set_result({"mode": "LIVE", "live_url": "https://cdn.example/live.m3u8"})
        self.driver._scan_finished(KEY, ScanSlot(future, time.time(), manual=False, timeout=60))
        self.sync.assert_not_called()

    def test_app_without_central_sync_does_not_crash(self):
        del self.app.central_sync
        self.finish(TestLiveScans.live("https://cdn.example/live.m3u8"))
        self.assertEqual(self.entry.live_url, "https://cdn.example/live.m3u8")


if __name__ == "__main__":
    unittest.main()
