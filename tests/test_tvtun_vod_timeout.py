import pytest
from unittest import mock
from concurrent.futures import Future
import time
from tvtester.ui.tvtun_driver import TvTunDriver, ScanSlot, VodResolveResult
from tvtester.catalog.tvtun_store import TvTunEntry
from tvtester.models import Kind

def _make_driver():
    class _App:
        def __init__(self):
            self.settings = mock.Mock()
            self.settings.recheck_workers = 2
            self.settings.recheck_timeout_s = 0.5
            self.browser_state = "ready"
            self.log_line = mock.Mock()
            self.root = mock.Mock()
        def safe(self, action, *args): return action(*args)

    app = _App()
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
    return driver

def test_resolve_finished_success_before_timeout():
    """Future finalizat normal înainte de timeout: rezultat normal."""
    driver = _make_driver()
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", mode="VOD")
    driver.store.get = mock.Mock(return_value=e)

    future = Future()
    future.set_result({"vod": [{"prog_id": "1", "stream_url": "https://a.com"}]})
    slot = ScanSlot(future, time.monotonic(), manual=False, timeout=10.0, individual=True, prog_id="1")
    driver.slots["a"] = slot

    driver._harvest()
    assert "a" not in driver.slots
    assert driver._resolve_results.put.called
    result = driver._resolve_results.put.call_args[0][0]
    assert result.success
    assert result.stream_url == "https://a.com"

def test_resolve_cancelled_successfully():
    """Future anulat cu succes: fără rezultat publicat."""
    driver = _make_driver()
    future = Future()
    # set_running_or_notify_cancel pt a preveni cancel() să returneze True
    # dar aici vrem să returneze True, deci nu facem set_running_or_notify_cancel
    slot = ScanSlot(future, time.monotonic(), manual=False, timeout=0.1, individual=True, prog_id="1")
    driver.slots["a"] = slot
    # Simulează depășirea timeout-ului
    slot.started = time.monotonic() - 10

    driver._harvest()
    assert future.cancelled()
    assert "a" not in driver.slots
    driver._resolve_results.put.assert_not_called()

def test_resolve_timed_out_no_cancel():
    """Future care rulează și nu poate fi anulat: un singur rezultat de eșec."""
    driver = _make_driver()
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", mode="VOD")
    driver.store.get = mock.Mock(return_value=e)

    future = Future()
    future.set_running_or_notify_cancel()
    slot = ScanSlot(future, time.monotonic(), manual=False, timeout=0.1, individual=True, prog_id="1")
    driver.slots["a"] = slot
    # Simulează depășirea timeout-ului
    slot.started = time.monotonic() - 10

    driver._harvest()
    assert not future.cancelled()
    assert "a" not in driver.slots

    assert driver._resolve_results.put.call_count == 1
    result = driver._resolve_results.put.call_args[0][0]
    assert not result.success
    assert "timeout" in result.reason.lower()

def test_delayed_result_not_published():
    """Finalizarea ulterioară a Future-ului: niciun rezultat suplimentar."""
    driver = _make_driver()
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", mode="VOD")
    driver.store.get = mock.Mock(return_value=e)

    future = Future()
    future.set_running_or_notify_cancel()
    slot = ScanSlot(future, time.monotonic(), manual=False, timeout=0.1, individual=True, prog_id="1")
    driver.slots["a"] = slot
    slot.started = time.monotonic() - 10

    # Timeout
    driver._harvest()
    assert driver._resolve_results.put.call_count == 1

    # Future se termină acum
    future.set_result({"vod": [{"prog_id": "1", "stream_url": "https://a.com"}]})

    # Alt tick
    driver._harvest()
    assert driver._resolve_results.put.call_count == 1 # Nu s-a mai adăugat nimic

def test_resolve_channel_deleted_before_timeout():
    """Canal șters înainte de timeout: fără rezultat publicat."""
    driver = _make_driver()
    driver.store.get = mock.Mock(return_value=None)

    future = Future()
    future.set_running_or_notify_cancel()
    slot = ScanSlot(future, time.monotonic(), manual=False, timeout=0.1, individual=True, prog_id="1")
    driver.slots["a"] = slot
    slot.started = time.monotonic() - 10

    driver._harvest()
    driver._resolve_results.put.assert_not_called()

def test_normal_scan_regression():
    """Scanările normale continuă să folosească _scan_finished."""
    driver = _make_driver()
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", mode="VOD")
    driver.store.get = mock.Mock(return_value=e)

    future = Future()
    future.set_result({"reason": "", "mode": "VOD", "vod": []})
    slot = ScanSlot(future, time.monotonic(), manual=False, timeout=10.0, individual=False, prog_id="")
    driver.slots["a"] = slot

    with mock.patch.object(driver, "_scan_finished") as mock_scan:
        driver._harvest()
        mock_scan.assert_called_once()
