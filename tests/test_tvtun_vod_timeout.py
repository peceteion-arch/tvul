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
            self._browser = mock.Mock() # IMPORTANT: browser_state is 'ready', need _browser attribute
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
    driver._resolve_results = Queue()
    driver.dirty = False
    return driver

def test_new_resolution_can_start_after_timeout():
    """Slot eliberat după timeout: o nouă rezoluție poate porni pentru același canal."""
    driver = _make_driver()
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", mode="VOD")
    driver.store.get = mock.Mock(return_value=e)

    # 1. Rezoluție veche care expiră
    f1 = Future()
    f1.set_running_or_notify_cancel()
    driver.app._browser.scan_tvtun_tab.return_value = f1

    assert driver._resolve_single_vod(e, "1") is True
    slot_old = driver.slots["a"]
    slot_old.started = time.monotonic() - 100

    # 2. Timeout
    driver._harvest()
    assert "a" not in driver.slots
    results = list(driver.get_resolve_results())
    assert len(results) == 1
    assert results[0].success is False

    # 3. Nouă rezoluție pentru același canal
    f2 = Future()
    f2.set_result({"vod": [{"prog_id": "1", "stream_url": "https://a.com"}]})
    driver.app._browser.scan_tvtun_tab.return_value = f2

    assert driver._resolve_single_vod(e, "1") is True
    assert "a" in driver.slots

    # 4. Finalizare rezoluție nouă
    driver._harvest()
    assert "a" not in driver.slots
    results = list(driver.get_resolve_results())
    assert len(results) == 1
    assert results[0].success is True

def test_harvest_normal_scan_tolerance():
    """Scanările normale și manuale păstrează toleranța de 30 secunde."""
    driver = _make_driver()
    future = Future()

    # Slot normal (individual=False)
    slot = ScanSlot(future, time.monotonic() - (60 + 20), manual=False, timeout=60.0, individual=False)
    driver.slots["a"] = slot

    # 60 + 20 secunde scunse, timeout 60. Toleranța 30 secunde înseamnă că ar trebui să fie activ (60+20 < 60+30)
    driver._harvest()
    assert "a" in driver.slots, "Slot normal ar trebui să fie încă activ (toleranță 30s)"

    # Trecem de 30 secunde
    slot.started = time.monotonic() - (60 + 31)
    driver._harvest()
    assert "a" not in driver.slots, "Slot normal ar trebui să expire după 90s"

def test_harvest_manual_scan_tolerance():
    """Slot manual păstrează toleranța de 30 secunde."""
    driver = _make_driver()
    future = Future()

    slot = ScanSlot(future, time.monotonic() - (60 + 20), manual=True, timeout=60.0, individual=False)
    driver.slots["a"] = slot

    driver._harvest()
    assert "a" in driver.slots, "Slot manual ar trebui să fie încă activ"

def test_harvest_individual_resolution_strict_timeout():
    """Rezoluția individuală folosește timeout exact (fără toleranță)."""
    driver = _make_driver()
    future = Future()

    slot = ScanSlot(future, time.monotonic() - (60 + 5), manual=False, timeout=60.0, individual=True)
    driver.slots["a"] = slot

    driver._harvest()
    assert "a" not in driver.slots, "Rezoluție individuală ar trebui să expire la exact 60s"

def test_isolation_monitor_and_store_not_called():
    """_resolve_cancelled și _resolve_timed_out nu modifică store-ul și nu apelează Monitor."""
    driver = _make_driver()
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", mode="VOD")
    driver.store.get = mock.Mock(return_value=e)
    driver.store.apply_scan = mock.Mock()
    driver.store.apply_item_check = mock.Mock()
    driver.monitor = mock.Mock()

    # Timeout
    future = Future()
    future.set_running_or_notify_cancel()
    slot = ScanSlot(future, time.monotonic() - 100, manual=False, timeout=0.1, individual=True, prog_id="1")
    driver.slots["a"] = slot

    driver._harvest()

    driver.store.apply_scan.assert_not_called()
    driver.store.apply_item_check.assert_not_called()
    driver.monitor.abort_capture.assert_not_called()
    assert driver.dirty is False
