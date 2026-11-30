import pytest
from unittest import mock
from concurrent.futures import Future
import time
from queue import Queue
from tvtester.ui.tvtun_driver import TvTunDriver, ScanSlot, VodResolveResult
from tvtester.catalog.tvtun_store import TvTunEntry, TvTunItem
from tvtester.models import Kind
from tvtester.catalog.entries import ST_DEAD, ST_OK

def _make_driver():
    class _App:
        def __init__(self):
            self.settings = mock.Mock()
            self.settings.recheck_workers = 2
            self.settings.recheck_timeout_s = 0.5
            self.browser_state = "ready"
            self.log_line = mock.Mock()
            self.root = mock.Mock()
            self._browser = mock.Mock()
        def safe(self, action, *args): return action(*args)
        @property
        def browser(self): return self._browser

    app = _App()
    tab = mock.Mock()
    tab.app = app
    driver = TvTunDriver.__new__(TvTunDriver)
    driver.tab = tab
    driver.app = app
    driver.store = mock.Mock()
    driver.monitor = mock.Mock()
    driver.store.apply_scan = mock.Mock()
    driver.store.apply_item_check = mock.Mock()
    driver.slots = {}
    driver._results = Queue()
    driver._resolve_results = Queue()
    driver.dirty = False
    driver.checking = set()
    return driver

def test_relansare_resoluta_dupa_timeout():
    """Relansare completă: _resolve_single_vod pentru ambele, Future vechi întârziat nu afectează noul slot."""
    driver = _make_driver()
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", mode="VOD")
    driver.store.get = mock.Mock(return_value=e)

    # 1. Rezoluție veche care expiră (Future RUNNING, nu se poate anula)
    f1 = Future()
    f1.set_running_or_notify_cancel()
    driver.app._browser.scan_tvtun_tab.return_value = f1

    assert driver._resolve_single_vod(e, "1") is True
    slot_old = driver.slots["a"]
    # Mock monotonic
    with mock.patch("time.monotonic", return_value=1000):
        slot_old.started = 1000 - 100
        driver._harvest()

    assert "a" not in driver.slots
    res1 = driver.get_resolve_results()
    assert len(res1) == 1 and not res1[0].success

    # 2. Rezoluție nouă
    f2 = Future()
    driver.app._browser.scan_tvtun_tab.return_value = f2
    assert driver._resolve_single_vod(e, "1") is True
    assert "a" in driver.slots
    assert driver.slots["a"].future is f2

    # 3. Finalizează Future nou
    f2.set_result({"vod": [{"prog_id": "1", "stream_url": "https://a.com"}]})
    driver._harvest()
    assert "a" not in driver.slots

    res2 = driver.get_resolve_results()
    assert len(res2) == 1 and res2[0].success

    # 4. Finalizează Future vechi (tardiv)
    f1.set_result({"vod": [{"prog_id": "1", "stream_url": "https://a.com"}]})
    driver._harvest()
    assert driver.get_resolve_results() == [], "Future vechi nu publică nimic nou"

def test_harvest_individual_timeout_real_time():
    """Timeout individual nu aplică toleranța de 30s."""
    driver = _make_driver()
    future = Future()
    # timeout 60s. Started cu 65s în urmă
    slot = ScanSlot(future, time.monotonic() - 65, manual=False, timeout=60.0, individual=True)
    driver.slots["a"] = slot
    driver._harvest()
    assert "a" not in driver.slots

def test_harvest_normal_scan_tolerance():
    """Scanări normale cu toleranță 30s."""
    driver = _make_driver()
    future = Future()
    # timeout 60s. Started acum 70s (60 < 70 < 90) -> activ
    slot = ScanSlot(future, time.monotonic() - 70, manual=False, timeout=60.0, individual=False)
    driver.slots["a"] = slot
    driver._harvest()
    assert "a" in driver.slots

    # Started acum 95s (> 90) -> expirat
    slot.started = time.monotonic() - 95
    driver._harvest()
    assert "a" not in driver.slots
