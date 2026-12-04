import os
import tempfile
import unittest
import threading
import time
from concurrent.futures import Future
from pathlib import Path
from unittest import mock

from tvtester.catalog.tvtun_store import TvTunEntry, TvTunStore, MODE_LIVE, MODE_VOD
from tvtester.catalog.monitor import Monitor, MonitorPolicy, _iso
from tvtester.catalog.entries import ST_DEAD, ST_OK, ST_UNKNOWN
from tvtester.models import Kind
from tvtester.settings import Settings
from tvtester.ui.tvtun_driver import TvTunDriver, ScanSlot

class MockApp:
    def __init__(self, folder: Path):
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

    def quiet_hours(self):
        from tvtester.catalog.quiet import QuietHours
        return QuietHours()

class MockTab:
    def __init__(self, app):
        self.app = app
        self.refresh_all_rows = mock.Mock()
        self.refresh_row = mock.Mock()

class TestTvTunDriverIntegration(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.folder = Path(self.tmp.name)
        self.app = MockApp(self.folder)
        self.tab = MockTab(self.app)
        self.driver = TvTunDriver(self.tab)

        # Mock external effects to avoid real network/threading
        self._spawn_check_patch = mock.patch.object(self.driver, "_spawn_check")
        self._spawn_vod_checks_patch = mock.patch.object(self.driver, "_spawn_vod_checks")
        self.spawn_check = self._spawn_check_patch.start()
        self.spawn_vod = self._spawn_vod_checks_patch.start()

    def tearDown(self) -> None:
        self._spawn_check_patch.stop()
        self._spawn_vod_checks_patch.stop()
        self.driver.stop()
        self.tmp.cleanup()

    def test_scenario_a_live_https_valid(self):
        """Scenario A: LIVE HTTPS valid -> sync_source called once."""
        entry = TvTunEntry(key="live1", url="https://tvtun.com/c/1", name="Live 1")
        self.app.tvtun.entries.append(entry)

        future = Future()
        result = {
            "mode": MODE_LIVE,
            "live_url": "https://cdn.example/live.m3u8",
            "live_referer": "https://tvtun.com/",
            "channel_name": "Live 1"
        }
        future.set_result(result)
        slot = ScanSlot(future, time.time(), manual=False, timeout=60)

        self.driver._scan_finished("live1", slot)

        self.assertEqual(entry.mode, MODE_LIVE)
        self.assertEqual(entry.live_url, "https://cdn.example/live.m3u8")
        self.assertEqual(entry.live_referer, "https://tvtun.com/")
        self.assertTrue(entry.last_scan)

        self.spawn_check.assert_called_once_with(entry)
        self.app.central_sync.sync_source.assert_called_once_with("tvtun")

    def test_scenario_b_live_http_valid(self):
        """Scenario B: LIVE HTTP valid -> sync_source called once."""
        entry = TvTunEntry(key="live2", url="https://tvtun.com/c/2", name="Live 2")
        self.app.tvtun.entries.append(entry)

        future = Future()
        result = {
            "mode": MODE_LIVE,
            "live_url": "http://cdn.example/live.m3u8",
            "channel_name": "Live 2"
        }
        future.set_result(result)
        slot = ScanSlot(future, time.time(), manual=False, timeout=60)

        self.driver._scan_finished("live2", slot)

        self.assertEqual(entry.live_url, "http://cdn.example/live.m3u8")
        self.app.central_sync.sync_source.assert_called_once_with("tvtun")

    def test_scenario_c_live_invalid_url(self):
        """Scenario C: LIVE with invalid URL -> no Central Sync."""
        entry = TvTunEntry(key="live3", url="https://tvtun.com/c/3", name="Live 3")
        self.app.tvtun.entries.append(entry)

        future = Future()
        result = {
            "mode": MODE_LIVE,
            "live_url": "not-a-url",
            "channel_name": "Live 3"
        }
        future.set_result(result)
        slot = ScanSlot(future, time.time(), manual=False, timeout=60)

        self.driver._scan_finished("live3", slot)

        self.assertEqual(entry.live_url, "not-a-url")
        self.app.central_sync.sync_source.assert_not_called()

    def test_scenario_d_vod_with_programmes(self):
        """Scenario D: VOD with programmes -> no Central Sync, items resolved."""
        entry = TvTunEntry(key="vod1", url="https://tvtun.com/v/1", name="VOD 1")
        self.app.tvtun.entries.append(entry)

        future = Future()
        result = {
            "mode": MODE_VOD,
            "vod": [
                {"prog_id": "p1", "title": "Show 1", "stream_url": "https://cdn/1.m3u8", "referer": "R1"}
            ],
            "channel_name": "VOD 1"
        }
        future.set_result(result)
        slot = ScanSlot(future, time.time(), manual=False, timeout=60)

        self.driver._scan_finished("vod1", slot)

        self.assertEqual(entry.mode, MODE_VOD)
        self.assertEqual(len(entry.items), 1)
        self.assertEqual(entry.items[0].prog_id, "p1")
        self.assertEqual(entry.items[0].stream_url, "https://cdn/1.m3u8")
        self.assertTrue(entry.items[0].resolved_at)

        # apply_check(ST_OK) and monitor.on_check(ST_OK) should have happened
        self.assertEqual(entry.status, ST_OK)

        self.app.central_sync.sync_source.assert_not_called()
        self.spawn_vod.assert_called_once()

    def test_scenario_e_failed_scan(self):
        """Scenario E: Failed scan -> ST_DEAD, no Central Sync."""
        entry = TvTunEntry(key="fail1", url="https://tvtun.com/f/1", name="Fail 1")
        self.app.tvtun.entries.append(entry)

        # Simulate a real automatic capture start to increment attempts
        self.driver.monitor.mark_capture_started("fail1", entry)

        future = Future()
        future.set_exception(RuntimeError("Engine error"))
        slot = ScanSlot(future, time.time(), manual=False, timeout=60)

        self.driver._scan_finished("fail1", slot)

        self.assertEqual(entry.status, ST_DEAD)
        self.assertIn("Engine error", entry.detail)
        self.assertEqual(entry.attempts, 1) # first attempt failed
        self.assertTrue(entry.refresh_due) # should have scheduled retry
        self.app.central_sync.sync_source.assert_not_called()

    def test_scenario_f_cancelled_future(self):
        """Scenario F: Cancelled Future -> abort_capture, no Central Sync."""
        entry = TvTunEntry(key="cancel1", url="https://tvtun.com/c/1", name="Cancel 1")
        entry.attempts = 1 # pretend it was started
        self.app.tvtun.entries.append(entry)

        future = Future()
        future.cancel()
        slot = ScanSlot(future, time.time(), manual=False, timeout=60)

        self.driver._scan_finished("cancel1", slot)

        # entry.attempts should be restored to 0 by abort_capture
        self.assertEqual(entry.attempts, 0)
        self.app.central_sync.sync_source.assert_not_called()

if __name__ == "__main__":
    unittest.main()
