import pytest
from unittest import mock
from concurrent.futures import Future
import time
import threading
from queue import Queue
from tvtester.ui.tvtun_driver import (
    TvTunDriver,
    ScanSlot,
    VodResolveResult,
    VodCheckResult,
)
from tvtester.catalog.tvtun_store import TvTunEntry, TvTunItem
from tvtester.models import Kind
from tvtester.catalog.entries import ST_DEAD, ST_OK, ST_ERROR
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

        def safe(self, action, *args):
            return action(*args)

        @property
        def browser(self):
            return self._browser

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
    driver._shared_executor = None
    driver._executor_lock = threading.Lock()
    driver._driver_active = True
    driver._after_id = None
    driver._next_manual_start = 0.0
    driver._last_save = time.monotonic()
    driver._announced_pause = 0.0
    driver._net_warned = False
    driver.dirty = False
    driver.checking = set()
    driver.manual_queue = []
    return driver


def _make_entry_with_item(key="a", prog_id="1", stream_url="http://cdn.com/1.m3u8", referer="R"):
    e = TvTunEntry(key=key, url="https://tvtun.com/canal/?url=a", mode="VOD")
    i = TvTunItem(prog_id=prog_id, title=f"F{prog_id}", stream_url=stream_url, referer=referer)
    e.items = [i]
    return e


def _wait_for(check, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(0.01)
    return check()


def _finish_resolve(driver, key, prog_id, vod_result, future_state="done"):
    """Setează slotul individual și rulează _resolve_finished, apoi drenă rezultatele prin _tick."""
    from concurrent.futures import Future as _Future

    fut = _Future()
    driver.slots[key] = ScanSlot(
        fut, time.monotonic(), manual=False, timeout=60.0, individual=True, prog_id=prog_id
    )
    if future_state == "done":
        fut.set_result(vod_result)
    elif future_state == "cancelled":
        fut.cancel()
    elif future_state == "exception":
        fut.set_exception(RuntimeError("eroare simulată"))
    driver._resolve_finished(key, driver.slots.pop(key))
    # simulează consumul din _tick (singurul consumator autorizat)
    driver._drain_resolve_results()


# ---------- FAZA 3D.1: flux unic de consumare ----------
def test_resolve_result_consumed_via_tick_flow():
    """Rezultatul rezoluției e consumat prin _tick() -> _drain_resolve_results()."""
    driver = _make_driver()
    e = _make_entry_with_item(prog_id="1")
    driver.store.get = mock.Mock(return_value=e)

    started = threading.Event()
    finished = threading.Event()

    def slow_check(url, referer, timeout):
        started.set()
        finished.wait(timeout=5)
        return CheckResult("ok", "bun", 10)

    with mock.patch("tvtester.ui.tvtun_driver.check_stream", side_effect=slow_check):
        vod_result = {
            "reason": "",
            "mode": "VOD",
            "vod": [{"prog_id": "1", "title": "F1", "stream_url": "http://cdn.com/1.m3u8", "referer": "R"}],
        }
        _finish_resolve(driver, "a", "1", vod_result)

        assert started.wait(timeout=5), "check_stream nu a fost apelat"
        finished.set()
        # Workerul are nevoie de un moment pentru a pune rezultatul în coadă
        time.sleep(0.05)

    results = driver.get_vod_check_results()
    assert len(results) == 1
    assert results[0].entry_key == "a"
    assert results[0].prog_id == "1"
    assert results[0].status == "ok"


def test_resolve_result_not_processed_twice():
    """Rezultatul nu este procesat de două ori (singurul consumator este _tick)."""
    driver = _make_driver()
    e = _make_entry_with_item(prog_id="1")
    driver.store.get = mock.Mock(return_value=e)

    call_count = 0

    def counting_check(url, referer, timeout):
        nonlocal call_count
        call_count += 1
        return CheckResult("ok", "bun", 10)

    with mock.patch("tvtester.ui.tvtun_driver.check_stream", side_effect=counting_check):
        vod_result = {
            "reason": "",
            "mode": "VOD",
            "vod": [{"prog_id": "1", "title": "F1", "stream_url": "http://cdn.com/1.m3u8", "referer": "R"}],
        }
        _finish_resolve(driver, "a", "1", vod_result)

        # rulează din nou drain — nu trebuie să mai lanseze nimic (coada e goală după primul consum)
        driver._drain_resolve_results()
        assert call_count == 1, f"verificarea a fost lansată de {call_count} ori"


def test_resolve_failed_does_not_trigger_http_check():
    """Rezoluție eșuată → nu se pornește verificarea HTTP."""
    driver = _make_driver()
    e = _make_entry_with_item(prog_id="1")
    driver.store.get = mock.Mock(return_value=e)

    with mock.patch("tvtester.ui.tvtun_driver.check_stream") as mock_check:
        vod_result = {"reason": "eroare", "mode": "VOD", "vod": []}
        _finish_resolve(driver, "a", "1", vod_result)

        assert not mock_check.called

    assert driver.get_vod_check_results() == []


# ---------- Verificarea existenței programului ----------
def test_absent_prog_id_does_not_start_check():
    """Programul absent în itemuri → nu pornește verificarea."""
    driver = _make_driver()
    e = _make_entry_with_item(prog_id="2")  # item există doar pentru '2'
    driver.store.get = mock.Mock(return_value=e)

    with mock.patch("tvtester.ui.tvtun_driver.check_stream") as mock_check:
        vod_result = {
            "reason": "",
            "mode": "VOD",
            "vod": [{"prog_id": "99", "title": "F99", "stream_url": "http://cdn.com/99.m3u8", "referer": "R"}],
        }
        _finish_resolve(driver, "a", "99", vod_result)

        assert not mock_check.called


# ---------- ST_OK / ST_DEAD / ST_BLOCKED / ST_ERROR ----------
def test_st_ok_published_distinct():
    driver = _make_driver()
    e = _make_entry_with_item(prog_id="1")
    driver.store.get = mock.Mock(return_value=e)

    with mock.patch("tvtester.ui.tvtun_driver.check_stream") as mock_check:
        mock_check.return_value = CheckResult("ok", "bun", 10)
        vod_result = {
            "reason": "",
            "mode": "VOD",
            "vod": [{"prog_id": "1", "title": "F1", "stream_url": "http://cdn.com/1.m3u8", "referer": "R"}],
        }
        _finish_resolve(driver, "a", "1", vod_result)

    results = driver.get_vod_check_results()
    assert len(results) == 1
    assert results[0].status == "ok"


def test_st_dead_published_distinct():
    driver = _make_driver()
    e = _make_entry_with_item(prog_id="1")
    driver.store.get = mock.Mock(return_value=e)

    with mock.patch("tvtester.ui.tvtun_driver.check_stream") as mock_check:
        mock_check.return_value = CheckResult("dead", "HTTP 404", 10)
        vod_result = {
            "reason": "",
            "mode": "VOD",
            "vod": [{"prog_id": "1", "title": "F1", "stream_url": "http://cdn.com/1.m3u8", "referer": "R"}],
        }
        _finish_resolve(driver, "a", "1", vod_result)

    results = driver.get_vod_check_results()
    assert len(results) == 1
    assert results[0].status == "dead"
    # nu e transformat în ST_DEAD al catalogului (izolare)
    driver.store.apply_item_check.assert_not_called()


def test_st_blocked_published_distinct():
    driver = _make_driver()
    e = _make_entry_with_item(prog_id="1")
    driver.store.get = mock.Mock(return_value=e)

    with mock.patch("tvtester.ui.tvtun_driver.check_stream") as mock_check:
        mock_check.return_value = CheckResult("blocked", "HTTP 403", 10)
        vod_result = {
            "reason": "",
            "mode": "VOD",
            "vod": [{"prog_id": "1", "title": "F1", "stream_url": "http://cdn.com/1.m3u8", "referer": "R"}],
        }
        _finish_resolve(driver, "a", "1", vod_result)

    results = driver.get_vod_check_results()
    assert len(results) == 1
    assert results[0].status == "blocked"


# ---------- Excepția workerului produce ST_ERROR ----------
def test_worker_exception_produces_st_error():
    """Excepția în worker publicează VodCheckResult cu status=ST_ERROR."""
    driver = _make_driver()
    e = _make_entry_with_item(prog_id="1")
    driver.store.get = mock.Mock(return_value=e)

    finished = threading.Event()

    def boom(*args):
        finished.set()
        raise RuntimeError("crash simulat")

    with mock.patch("tvtester.ui.tvtun_driver.check_stream", boom):
        vod_result = {
            "reason": "",
            "mode": "VOD",
            "vod": [{"prog_id": "1", "title": "F1", "stream_url": "http://cdn.com/1.m3u8", "referer": "R"}],
        }
        _finish_resolve(driver, "a", "1", vod_result)

        assert finished.wait(timeout=5), "workerul nu a executat check_stream"

    results = driver.get_vod_check_results()
    assert len(results) == 1
    r = results[0]
    assert r.status == ST_ERROR
    assert r.entry_key == "a"
    assert r.prog_id == "1"
    assert r.stream_url == "http://cdn.com/1.m3u8"
    assert r.referer == "R"
    assert "crash simulat" in r.detail


def test_worker_exception_releases_check_id():
    """Identificatorul este eliberat după excepția workerului."""
    driver = _make_driver()
    e = _make_entry_with_item(prog_id="1")
    driver.store.get = mock.Mock(return_value=e)

    check_id = "vod-resolve:a:1"

    finished = threading.Event()

    def boom(*args):
        finished.set()
        raise RuntimeError("crash simulat")

    with mock.patch("tvtester.ui.tvtun_driver.check_stream", boom):
        vod_result = {
            "reason": "",
            "mode": "VOD",
            "vod": [{"prog_id": "1", "title": "F1", "stream_url": "http://cdn.com/1.m3u8", "referer": "R"}],
        }
        _finish_resolve(driver, "a", "1", vod_result)

        assert finished.wait(timeout=5), "workerul nu a executat check_stream"

    assert check_id not in driver.checking, "identificatorul verificării a fost eliberat după excepție"


# ---------- Ștergerea canalului în timpul verificării ----------
def test_channel_deleted_during_check_no_catalog_change():
    """Canalul șters între pornire și finalizare → nicio modificare în catalog."""
    driver = _make_driver()
    e = _make_entry_with_item(prog_id="1")
    driver.store.get = mock.Mock(return_value=e)

    # Verificarea este întârsă — canalul e șters înainte ca workerul să termine
    deleted = threading.Event()
    finished = threading.Event()

    def slow_check(url, referer, timeout):
        deleted.wait(timeout=2)
        finished.set()
        return CheckResult("ok", "bun", 10)

    with mock.patch("tvtester.ui.tvtun_driver.check_stream", slow_check):
        vod_result = {
            "reason": "",
            "mode": "VOD",
            "vod": [{"prog_id": "1", "title": "F1", "stream_url": "http://cdn.com/1.m3u8", "referer": "R"}],
        }
        _finish_resolve(driver, "a", "1", vod_result)

        # Ștergem canalul din store în timp ce verificarea rulează
        driver.store.get = mock.Mock(return_value=None)
        deleted.set()  # lăsăm workerul să termina

        assert finished.wait(timeout=5), "workerul nu a terminat"

    # Nicio modificare în catalog (fără apply_item_check / apply_scan / save)
    driver.store.apply_item_check.assert_not_called()
    driver.store.apply_scan.assert_not_called()
    driver.store.save.assert_not_called()


# ---------- FAZA 3D.2: Lifecycle executor ---

def test_no_submit_after_shutdown():
    """Nu se pot programa verificări după shutdown al executorului."""
    driver = _make_driver()
    e = _make_entry_with_item(prog_id="1")
    driver.store.get = mock.Mock(return_value=e)

    driver.stop()  # începe fără executor (None)
    assert driver._shared_executor is None
    assert not driver._driver_active

    # Driverv opriesc nu trebuie să accepte submit-uri, nici să creeze executor
    vod_result = {
        "reason": "", "mode": "VOD",
        "vod": [{"prog_id": "1", "title": "F1", "stream_url": "http://cdn.com/1.m3u8", "referer": "R"}],
    }
    _finish_resolve(driver, "a", "1", vod_result)

    assert driver._shared_executor is None, "driverul oprit nu trebuie să creeze executor"
    assert driver.get_vod_check_results() == [], "nu trebuie să se publice rezultate"


def test_restart_after_stop_creates_new_executor():
    """Restart pe același obiect: executorul #1 este shutdown, executorul #2 e diferit."""
    driver = _make_driver()
    e = _make_entry_with_item(prog_id="1")
    driver.store.get = mock.Mock(return_value=e)

    vod_result = {
        "reason": "", "mode": "VOD",
        "vod": [{"prog_id": "1", "title": "F1", "stream_url": "http://cdn.com/1.m3u8", "referer": "R"}],
    }
    _finish_resolve(driver, "a", "1", vod_result)
    executor1 = driver._shared_executor
    assert executor1 is not None

    # Verificarea #1 rulează într-un worker real; dacă restartăm cât id-ul ei e încă în `checking`,
    # a doua rezolvare e ignorată ca duplicat și executorul #2 nu se mai creează (cursă în test).
    assert _wait_for(lambda: not driver.checking), "verificarea #1 nu și-a eliberat id-ul"

    driver.stop()
    # După stop, executorul e eliberat din referință (shutdown în fundal)
    assert driver._shared_executor is None

    # Restart pe același obiect — reactivare acceptare verificări
    driver.start()

    # Următoarea verificare crează executorul #2
    _finish_resolve(driver, "a", "1", vod_result)

    # Verificarea e async, deci executarea e în worker - așteptăm puțin
    time.sleep(0.1)
    executor2 = driver._shared_executor

    assert executor2 is not None
    assert executor2 is not executor1, "executorul #2 trebuie să diferă de cel #1 (shutdown)"
    assert driver._driver_active, "driverul trebuie să fie activ după restart"


def test_driver_active_start_stop():
    """Starea lifecycle: activ → oprit → activ."""
    driver = _make_driver()
    assert driver._driver_active

    driver.stop()
    assert not driver._driver_active
    assert driver._shared_executor is None

    driver.start()
    assert driver._driver_active
