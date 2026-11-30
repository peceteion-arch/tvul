import pytest
from unittest import mock
from concurrent.futures import Future
import time
import threading
from queue import Queue
from tvtester.ui.tvtun_driver import TvTunDriver, ScanSlot, VodResolveResult, VodCheckResult
from tvtester.catalog.tvtun_store import TvTunEntry, TvTunItem
from tvtester.models import Kind
from tvtester.catalog.entries import ST_DEAD, ST_OK
from tvtester.recheck import CheckResult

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
    driver._vod_check_results = Queue()
    driver.dirty = False
    driver.checking = set()
    return driver

def test_resolve_finished_triggers_http_check():
    """Rezoluție reușită -> pornește check_stream() și raportează în _results."""
    driver = _make_driver()
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", mode="VOD")
    driver.store.get = mock.Mock(return_value=e)

    # Mock check_stream
    with mock.patch("tvtester.ui.tvtun_driver.check_stream") as mock_check:
        mock_check.return_value = CheckResult("ok", "bun", 10)

        vod_result = {
            "reason": "", "mode": "VOD",
            "vod": [{"prog_id": "1", "title": "F1", "stream_url": "http://cdn.com/1.m3u8", "referer": "R"}]
        }

        fut = Future()
        fut.set_result(vod_result)

        slot = ScanSlot(fut, time.monotonic(), manual=False, timeout=10.0, individual=True, prog_id="1")
        driver._resolve_finished("a", slot)

        time.sleep(0.1)
        mock_check.assert_called_with("http://cdn.com/1.m3u8", "R", 0.5)

        results = driver.get_vod_check_results()
        assert len(results) == 1
        assert results[0].entry_key == "a" and results[0].prog_id == "1"
        assert results[0].stream_url == "http://cdn.com/1.m3u8"
        assert results[0].referer == "R"
        assert results[0].success is True
        assert results[0].status == "ok"
        assert results[0].detail == "bun"

def test_resolve_failed_does_not_trigger_http_check():
    driver = _make_driver()
    with mock.patch("tvtester.ui.tvtun_driver.check_stream") as mock_check:
        fut = Future()
        fut.set_result({"reason": "eroare", "mode": "VOD", "vod": []})

        slot = ScanSlot(fut, time.monotonic(), manual=False, timeout=10.0, individual=True, prog_id="1")
        driver._resolve_finished("a", slot)

        time.sleep(0.05)
        mock_check.assert_not_called()
        assert driver._results.empty()

def test_resolve_invalid_url_does_not_trigger_http_check():
    driver = _make_driver()
    with mock.patch("tvtester.ui.tvtun_driver.check_stream") as mock_check:
        fut = Future()
        fut.set_result({"vod": [{"prog_id": "1", "stream_url": "javascript:alert(1)"}]})

        slot = ScanSlot(fut, time.monotonic(), manual=False, timeout=10.0, individual=True, prog_id="1")
        driver._resolve_finished("a", slot)

        time.sleep(0.05)
        mock_check.assert_not_called()

def test_st_dead_published_without_store_save():
    """Rezultatul ST_DEAD este publicat în coada VodCheckResult, fără a salva URL-ul în store."""
    driver = _make_driver()
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", mode="VOD")
    e.apply_item_check = mock.Mock()
    e.apply_scan = mock.Mock()
    driver.store.get = mock.Mock(return_value=e)
    driver.store.save = mock.Mock()

    with mock.patch("tvtester.ui.tvtun_driver.check_stream") as mock_check:
        mock_check.return_value = CheckResult("dead", "HTTP 404", 10)

        vod_result = {
            "reason": "", "mode": "VOD",
            "vod": [{"prog_id": "1", "title": "F1", "stream_url": "http://cdn.com/1.m3u8", "referer": "R"}]
        }
        fut = Future()
        fut.set_result(vod_result)

        slot = ScanSlot(fut, time.monotonic(), manual=False, timeout=10.0, individual=True, prog_id="1")
        driver._resolve_finished("a", slot)

        time.sleep(0.1)

    results = driver.get_vod_check_results()
    assert len(results) == 1
    r = results[0]
    assert r.entry_key == "a"
    assert r.prog_id == "1"
    assert r.stream_url == "http://cdn.com/1.m3u8"
    assert r.referer == "R"
    assert r.success is True
    assert r.status == "dead"
    assert r.detail == "HTTP 404"
    # store nu e modificat (fără apply_item_check / apply_scan / monitor)
    e.apply_item_check.assert_not_called()
    e.apply_scan.assert_not_called()
    driver.store.save.assert_not_called()


def test_st_blocked_published_distinct():
    """Rezultatul ST_BLOCKED este publicat distinct, fără a fi transformat în ST_DEAD."""
    driver = _make_driver()
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", mode="VOD")
    driver.store.get = mock.Mock(return_value=e)

    with mock.patch("tvtester.ui.tvtun_driver.check_stream") as mock_check:
        mock_check.return_value = CheckResult("blocked", "HTTP 403", 10)

        vod_result = {
            "reason": "", "mode": "VOD",
            "vod": [{"prog_id": "1", "title": "F1", "stream_url": "http://cdn.com/1.m3u8", "referer": "R"}]
        }
        fut = Future()
        fut.set_result(vod_result)

        slot = ScanSlot(fut, time.monotonic(), manual=False, timeout=10.0, individual=True, prog_id="1")
        driver._resolve_finished("a", slot)

        time.sleep(0.1)

    results = driver.get_vod_check_results()
    assert len(results) == 1
    assert results[0].status == "blocked"


def test_st_error_published_distinct():
    """Rezultatul ST_ERROR este publicat distinct."""
    driver = _make_driver()
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", mode="VOD")
    driver.store.get = mock.Mock(return_value=e)

    with mock.patch("tvtester.ui.tvtun_driver.check_stream") as mock_check:
        mock_check.return_value = CheckResult("error", "rețea: timeout", 10)

        vod_result = {
            "reason": "", "mode": "VOD",
            "vod": [{"prog_id": "1", "title": "F1", "stream_url": "http://cdn.com/1.m3u8", "referer": "R"}]
        }
        fut = Future()
        fut.set_result(vod_result)

        slot = ScanSlot(fut, time.monotonic(), manual=False, timeout=10.0, individual=True, prog_id="1")
        driver._resolve_finished("a", slot)

        time.sleep(0.1)

    results = driver.get_vod_check_results()
    assert len(results) == 1
    assert results[0].status == "error"
    assert results[0].detail == "rețea: timeout"


def test_worker_exception_releases_check_id():
    """Excepția în worker eliberează identificatorul de verificare și nu blochează driverul."""
    driver = _make_driver()
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", mode="VOD")
    driver.store.get = mock.Mock(return_value=e)

    check_id = "a:1"

    def boom(*args):
        raise RuntimeError("crash simulat")

    with mock.patch("tvtester.ui.tvtun_driver.check_stream", boom):
        vod_result = {
            "reason": "", "mode": "VOD",
            "vod": [{"prog_id": "1", "title": "F1", "stream_url": "http://cdn.com/1.m3u8", "referer": "R"}]
        }
        fut = Future()
        fut.set_result(vod_result)

        slot = ScanSlot(fut, time.monotonic(), manual=False, timeout=10.0, individual=True, prog_id="1")
        driver._resolve_finished("a", slot)

        # așteptăm thread-ul de fundal să termine
        deadline = time.monotonic() + 5
        while check_id in driver.checking and time.monotonic() < deadline:
            time.sleep(0.01)

    assert check_id not in driver.checking, "identificatorul verificării a fost eliberat după excepție"
    # driverul mai funcționează: o nouă verificare poate porni (după eliberare)
    driver.checking.clear()

    with mock.patch("tvtester.ui.tvtun_driver.check_stream") as mock_check:
        mock_check.return_value = CheckResult("ok", "bun", 10)
        vod_result = {
            "reason": "", "mode": "VOD",
            "vod": [{"prog_id": "2", "title": "F2", "stream_url": "http://cdn.com/2.m3u8", "referer": "R"}]
        }
        fut = Future()
        fut.set_result(vod_result)
        slot = ScanSlot(fut, time.monotonic(), manual=False, timeout=10.0, individual=True, prog_id="2")
        driver._resolve_finished("a", slot)

        time.sleep(0.2)

    assert mock_check.called, "driverul mai funcționează după excepția anterioară"


def test_channel_deleted_before_finish_no_catalog_change():
    """Canalul șters între pornire și finalizare → nicio modificare în catalog."""
    driver = _make_driver()
    driver.store.get = mock.Mock(return_value=None)  # canalul a fost șters

    # Creează un mock pentru `e` în cazul în care e nevoie
    e = mock.Mock()

    with mock.patch("tvtester.ui.tvtun_driver.check_stream") as mock_check:
        vod_result = {
            "reason": "", "mode": "VOD",
            "vod": [{"prog_id": "1", "title": "F1", "stream_url": "http://cdn.com/1.m3u8", "referer": "R"}]
        }
        fut = Future()
        fut.set_result(vod_result)

        slot = ScanSlot(fut, time.monotonic(), manual=False, timeout=10.0, individual=True, prog_id="1")
        driver._resolve_finished("a", slot)

        time.sleep(0.1)
        mock_check.assert_not_called()  # canalul nu mai există → nu se pornește verificarea

    # nicio modificare în store
    e.apply_item_check.assert_not_called()
    driver.store.save.assert_not_called()


def test_duplicate_check_not_started():
    """Același (entry_key, prog_id) nu e verificat de două ori simultan."""
    driver = _make_driver()
    driver.app.settings.recheck_workers = 1
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", mode="VOD")
    driver.store.get = mock.Mock(return_value=e)

    check_id = "a:1"
    driver.checking.add(check_id)  # deja in-flight

    calls = []

    def slow_check(*args):
        calls.append(args)
        time.sleep(0.2)
        return CheckResult("ok", "bun", 10)

    with mock.patch("tvtester.ui.tvtun_driver.check_stream", slow_check):
        vod_result = {
            "reason": "", "mode": "VOD",
            "vod": [{"prog_id": "1", "title": "F1", "stream_url": "http://cdn.com/1.m3u8", "referer": "R"}]
        }
        fut = Future()
        fut.set_result(vod_result)

        slot = ScanSlot(fut, time.monotonic(), manual=False, timeout=10.0, individual=True, prog_id="1")
        driver._resolve_finished("a", slot)

        time.sleep(0.4)

    # nu s-a lansat verificarea (identificatorul era deja in-flight)
    assert calls == [], "verificarea duplicată nu a fost pornisă"


def test_check_stream_respects_worker_limit():
    """Verificarea HTTP respectă limita de workers."""
    driver = _make_driver()
    driver.app.settings.recheck_workers = 1

    # Simulează verificare lungă
    lock = threading.Lock()
    active_checks = 0
    max_active = 0

    def slow_check(*args):
        nonlocal active_checks, max_active
        with lock:
            active_checks += 1
            max_active = max(max_active, active_checks)
        time.sleep(0.2)
        with lock:
            active_checks -= 1
        return CheckResult(ST_OK, "bun", 10)

    with mock.patch("tvtester.ui.tvtun_driver.check_stream", slow_check):
        res1 = VodResolveResult(
            entry_key="a", prog_id="1", stream_url="http://c.com/1", referer="R", success=True
        )
        res2 = VodResolveResult(
            entry_key="a", prog_id="2", stream_url="http://c.com/2", referer="R", success=True
        )
        driver._spawn_vod_check_from_resolve(res1)
        driver._spawn_vod_check_from_resolve(res2)

        time.sleep(0.6)
        assert max_active == 1, f"A depășit limita de worker, max_active={max_active}"
