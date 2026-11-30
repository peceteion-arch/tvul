import pytest
from unittest import mock
from concurrent.futures import Future
from queue import Queue, Empty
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
    driver._resolve_results = Queue()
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
    assert driver._resolve_results.qsize() == 1
    result = driver._resolve_results.get_nowait()
    assert result.success
    assert result.stream_url == "https://a.com"

def test_resolve_cancelled_successfully():
    """Future anulat cu succes: fără rezultat publicat."""
    driver = _make_driver()
    future = Future()
    # Nu a pornit încă, cancel() va returna True
    slot = ScanSlot(future, time.monotonic(), manual=False, timeout=0.1, individual=True, prog_id="1")
    driver.slots["a"] = slot
    # Simulează depășirea timeout-ului
    slot.started = time.monotonic() - 10

    driver._harvest()
    assert future.cancelled()
    assert "a" not in driver.slots
    assert driver._resolve_results.qsize() == 0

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

    assert driver._resolve_results.qsize() == 1
    result = driver._resolve_results.get_nowait()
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
    assert driver._resolve_results.qsize() == 1

    # Future se termină acum
    future.set_result({"vod": [{"prog_id": "1", "stream_url": "https://a.com"}]})

    # Alt tick
    driver._harvest()
    assert driver._resolve_results.qsize() == 1 # Nu s-a mai adăugat nimic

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
    assert driver._resolve_results.qsize() == 0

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

def test_new_resolution_can_start_after_timeout():
    """Slot eliberat după timeout: o nouă rezoluție poate porni pentru același canal."""
    driver = _make_driver()
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", mode="VOD")
    driver.store.get = mock.Mock(return_value=e)

    # Rezoluție veche care expiră
    future_old = Future()
    future_old.set_running_or_notify_cancel()
    slot_old = ScanSlot(future_old, time.monotonic(), manual=False, timeout=0.1, individual=True, prog_id="1")
    driver.slots["a"] = slot_old
    slot_old.started = time.monotonic() - 10

    driver._harvest()
    assert "a" not in driver.slots
    assert driver._resolve_results.qsize() == 1

    # Nouă rezoluție pentru același canal
    future_new = Future()
    future_new.set_result({"vod": [{"prog_id": "1", "stream_url": "https://a.com"}]})
    slot_new = ScanSlot(future_new, time.monotonic(), manual=False, timeout=10.0, individual=True, prog_id="1")
    driver.slots["a"] = slot_new

    driver._harvest()
    assert "a" not in driver.slots
    assert driver._resolve_results.qsize() == 2
    results = list(driver.get_resolve_results())
    assert results[0].success is False
    assert results[1].success is True

def test_timeout_does_not_modify_store_or_dirty():
    """_resolve_timed_out nu modifică store-ul și nu setează dirty."""
    driver = _make_driver()
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", mode="VOD")
    driver.store.get = mock.Mock(return_value=e)

    future = Future()
    future.set_running_or_notify_cancel()
    slot = ScanSlot(future, time.monotonic(), manual=False, timeout=0.1, individual=True, prog_id="1")
    driver.slots["a"] = slot
    slot.started = time.monotonic() - 10

    driver._harvest()

    # store nu a fost modificat
    driver.store.apply_scan.assert_not_called()
    driver.store.apply_item_check.assert_not_called()
    assert driver.dirty is False

def test_timeout_does_not_call_monitor_or_apply_methods():
    """_resolve_cancelled/_resolve_timed_out nu apelează Monitor sau apply_*."""
    driver = _make_driver()
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", mode="VOD")
    driver.store.get = mock.Mock(return_value=e)
    driver.monitor = mock.Mock() # Fix missing attribute
    driver.store.apply_scan = mock.Mock()
    driver.store.apply_item_check = mock.Mock()

    # cancel reușit
    future_cancelled = Future()
    slot_cancelled = ScanSlot(future_cancelled, time.monotonic(), manual=False, timeout=0.1, individual=True, prog_id="1")
    driver.slots["a"] = slot_cancelled
    slot_cancelled.started = time.monotonic() - 10

    driver._harvest()

    # Nu a fost apelat Monitor.abort_capture
    driver.monitor.abort_capture.assert_not_called()
    # Nu a fost apelat apply_scan / apply_check
    driver.store.apply_scan.assert_not_called()
    driver.store.apply_item_check.assert_not_called()
    # Nu s-a publicat rezultat
    assert driver._resolve_results.qsize() == 0
