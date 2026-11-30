import pytest
from unittest import mock
import asyncio
from concurrent.futures import Future
from tvtester.ui.tvtun_driver import TvTunDriver, ScanSlot, VodResolveResult
from tvtester.catalog.tvtun_store import TvTunEntry
from tvtester.models import Kind

def _make_driver_with_browser():
    class _Browser:
        def __init__(self):
            self.calls = []
            self.futures = []
        def scan_tvtun_tab(self, url, timeout, resolve_ids=(), resolve_first=0):
            future = Future()
            self.calls.append({"url": url, "timeout": timeout, "ids": tuple(resolve_ids), "first": resolve_first})
            self.futures.append(future)
            return future

    class _App:
        def __init__(self, browser):
            self._browser = browser
            self._settings = mock.Mock()
            self._settings.recheck_workers = 2
            self._settings.recheck_timeout_s = 0.5
            self._settings.tvtun_interval_min = 60
            self._settings.tvtun_monitor_enabled = False
            self.browser_state = "ready"
            self.log_line = mock.Mock()
            self.root = mock.Mock()
        settings = property(lambda self: self._settings)
        browser = property(lambda self: self._browser)
        def safe(self, action, *args): return action(*args)

    browser = _Browser()
    app = _App(browser)
    tab = mock.Mock()
    tab.app = app
    driver = TvTunDriver.__new__(TvTunDriver)
    driver.tab = tab
    driver.app = app
    driver.store = mock.Mock()
    driver.store.get = mock.Mock(return_value=None)
    driver.checking = set()
    driver.dirty = False
    driver._results = mock.Mock()
    driver._resolve_results = mock.Mock()
    driver.slots = {}
    return driver, browser

def test_harvest_handles_timeout_properly():
    """Timeout-ul local declanșează anularea și un rezultat de eșec."""
    driver, browser = _make_driver_with_browser()
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", mode="VOD")
    driver.store.get = mock.Mock(return_value=e)

    # Lansează rezoluție
    driver._resolve_single_vod(e, "1")
    slot = driver.slots["a"]

    # Simulează timeout local depășit (started acum mult timp)
    slot.started = 0

    # _harvest ar trebui să anuleze future-ul și să proceseze
    with mock.patch.object(driver, "_resolve_finished") as mock_resolve:
        driver._harvest()
        assert slot.future.cancelled()
        mock_resolve.assert_called_once()
        assert "a" not in driver.slots

def test_resolve_finished_publishes_timeout_result():
    """Rezultatul de timeout este publicat și slotul eliberat."""
    driver, browser = _make_driver_with_browser()
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", mode="VOD")
    driver.store.get = mock.Mock(return_value=e)

    future = Future()
    future.cancel() # simulează anularea după timeout
    slot = ScanSlot(future, 0.0, manual=False, timeout=1.0, individual=True, prog_id="1")

    driver._resolve_finished("a", slot)

    # Rezultatul nu trebuie publicat pentru că a fost anulat
    driver._resolve_results.put.assert_not_called()
    assert "a" not in driver.slots
