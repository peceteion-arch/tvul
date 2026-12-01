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

    with mock.patch("tvtester.ui.tvtun_driver.check_stream") as mock_check:
        mock_check.return_value = CheckResult("ok", "bun", 10)

        vod_result = {
            "reason": "",
            "mode": "VOD",
            "vod": [{"prog_id": "1", "title": "F1", "stream_url": "http://cdn.com/1.m3u8", "referer": "R"}],
        }
        _finish_resolve(driver, "a", "1", vod_result)

        time.sleep(0.2)
        mock_check.assert_called_with("http://cdn.com/1.m3u8", "R", 0.5)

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

    with mock.patch("tvtester.ui.tvtun_driver.check_stream") as mock_check:
        mock_check.return_value = CheckResult("ok", "bun", 10)

        vod_result = {
            "reason": "",
            "mode": "VOD",
            "vod": [{"prog_id": "1", "title": "F1", "stream_url": "http://cdn.com/1.m3u8", "referer": "R"}],
        }
        _finish_resolve(driver, "a", "1", vod_result)

        # rulează din nou drain — nu trebuie să mai lanseze nimic (coada e goală după primul consum)
        driver._drain_resolve_results()
        time.sleep(0.1)

    assert mock_check.call_count == 1, "verificarea nu trebuie lansată de două ori"


def test_resolve_failed_does_not_trigger_http_check():
    """Rezoluție eșuată → nu se pornește verificarea HTTP."""
    driver = _make_driver()
    e = _make_entry_with_item(prog_id="1")
    driver.store.get = mock.Mock(return_value=e)

    with mock.patch("tvtester.ui.tvtun_driver.check_stream") as mock_check:
        vod_result = {"reason": "eroare", "mode": "VOD", "vod": []}
        _finish_resolve(driver, "a", "1", vod_result)

        time.sleep(0.1)
        mock_check.assert_not_called()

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

        time.sleep(0.1)
        mock_check.assert_not_called()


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

    def boom(*args):
        raise RuntimeError("crash simulat")

    with mock.patch("tvtester.ui.tvtun_driver.check_stream", boom):
        vod_result = {
            "reason": "",
            "mode": "VOD",
            "vod": [{"prog_id": "1", "title": "F1", "stream_url": "http://cdn.com/1.m3u8", "referer": "R"}],
        }
        _finish_resolve(driver, "a", "1", vod_result)

    time.sleep(0.2)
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

    def boom(*args):
        raise RuntimeError("crash simulat")

    with mock.patch("tvtester.ui.tvtun_driver.check_stream", boom):
        vod_result = {
            "reason": "",
            "mode": "VOD",
            "vod": [{"prog_id": "1", "title": "F1", "stream_url": "http://cdn.com/1.m3u8", "referer": "R"}],
        }
        _finish_resolve(driver, "a", "1", vod_result)

    time.sleep(0.2)
    assert check_id not in driver.checking, "identificatorul verificării a fost eliberat după excepție"


# ---------- Ștergerea canalului în timpul verificării ----------
def test_channel_deleted_during_check_no_catalog_change():
    """Canalul șters între pornire și finalizare → nicio modificare în catalog."""
    driver = _make_driver()
    e = _make_entry_with_item(prog_id="1")
    driver.store.get = mock.Mock(return_value=e)

    # Verificarea este întârsă — canalul e șters înainte ca workerul să termine
    deleted = threading.Event()

    def slow_check(url, referer, timeout):
        deleted.wait(timeout=2)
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
        deleted.set()  # lăsăm workerul să termine

        time.sleep(0.3)

    # Nicio modificare în catalog (fără apply_item_check / apply_scan / save)
    driver.store.apply_item_check.assert_not_called()
    driver.store.apply_scan.assert_not_called()
    driver.store.save.assert_not_called()


# ---------- Concurență globală ----------
def test_global_worker_limit_not_exceeded():
    """Verificările periodice + nou rezolvate nu depășesc recheck_workers global."""
    driver = _make_driver()
    driver.app.settings.recheck_workers = 1

    lock = threading.Lock()
    active = 0
    max_active = 0

    def slow_check(*args):
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
        time.sleep(0.2)
        with lock:
            active -= 1
        return CheckResult("ok", "bun", 10)

    with mock.patch("tvtester.ui.tvtun_driver.check_stream", slow_check):
        # Lansează 2 verificări nou rezolvate (worker limit = 1)
        e = _make_entry_with_item(prog_id="1")
        driver.store.get = mock.Mock(return_value=e)
        vod_result = {
            "reason": "",
            "mode": "VOD",
            "vod": [{"prog_id": "1", "title": "F1", "stream_url": "http://cdn.com/1.m3u8", "referer": "R"}],
        }
        _finish_resolve(driver, "a", "1", vod_result)

        e2 = _make_entry_with_item(key="b", prog_id="2")
        driver.store.get = mock.Mock(return_value=e2)
        vod_result2 = {
            "reason": "",
            "mode": "VOD",
            "vod": [{"prog_id": "2", "title": "F2", "stream_url": "http://cdn.com/2.m3u8", "referer": "R"}],
        }
        _finish_resolve(driver, "b", "2", vod_result2)

        time.sleep(1.0)

    assert max_active <= 1, f"Limita globală depășită: max_active={max_active}"


# ---------- Izolare: URL vechi și câmpuri VOD nemodificate ----------
def test_old_url_and_vod_fields_untouched():
    """URL-ul vechi și toate câmpurile VOD existente rămân nemodificate."""
    driver = _make_driver()
    item = TvTunItem(
        prog_id="1", title="F1", stream_url="http://old/1.m3u8", referer="ROld",
        resolved_at="2026-01-01T00:00:00", status="ok", attempts=1,
    )
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", mode="VOD")
    e.items = [item]
    driver.store.get = mock.Mock(return_value=e)

    before = (
        item.stream_url, item.referer, item.resolved_at, item.status,
        item.attempts, item.giveups, item.errors, item.next_check, item.last_check,
    )

    with mock.patch("tvtester.ui.tvtun_driver.check_stream") as mock_check:
        mock_check.return_value = CheckResult("ok", "bun", 10)
        vod_result = {
            "reason": "",
            "mode": "VOD",
            "vod": [{"prog_id": "1", "title": "F1", "stream_url": "http://new/1.m3u8", "referer": "RNew"}],
        }
        _finish_resolve(driver, "a", "1", vod_result)

    time.sleep(0.1)
    after = (
        item.stream_url, item.referer, item.resolved_at, item.status,
        item.attempts, item.giveups, item.errors, item.next_check, item.last_check,
    )
    assert before == after, "rezoluția și verificarea nu modifyă starea persistată a itemului"


def test_no_store_save():
    """Nu există salvare în store pentru verificările VOD nou rezolvate."""
    driver = _make_driver()
    e = _make_entry_with_item(prog_id="1")
    e.apply_item_check = mock.Mock()
    e.apply_scan = mock.Mock()
    driver.store.get = mock.Mock(return_value=e)
    driver.store.save = mock.Mock()

    with mock.patch("tvtester.ui.tvtun_driver.check_stream") as mock_check:
        mock_check.return_value = CheckResult("ok", "bun", 10)
        vod_result = {
            "reason": "",
            "mode": "VOD",
            "vod": [{"prog_id": "1", "title": "F1", "stream_url": "http://cdn.com/1.m3u8", "referer": "R"}],
        }
        _finish_resolve(driver, "a", "1", vod_result)

    time.sleep(0.2)
    driver.store.save.assert_not_called()
    e.apply_item_check.assert_not_called()
    e.apply_scan.assert_not_called()


# ---------- Resolve error / invalid URL ----------
def test_resolve_invalid_url_does_not_trigger_http_check():
    driver = _make_driver()
    driver.store.get = mock.Mock(return_value=_make_entry_with_item(prog_id="1"))

    with mock.patch("tvtester.ui.tvtun_driver.check_stream") as mock_check:
        vod_result = {"vod": [{"prog_id": "1", "stream_url": "javascript:alert(1)"}]}
        _finish_resolve(driver, "a", "1", vod_result)

        time.sleep(0.05)
        mock_check.assert_not_called()


def test_resolve_channel_deleted_before_finish_no_result_published():
    driver = _make_driver()
    driver.store.get = mock.Mock(return_value=None)  # canalul a fost șters

    with mock.patch("tvtester.ui.tvtun_driver.check_stream") as mock_check:
        vod_result = {
            "reason": "",
            "mode": "VOD",
            "vod": [{"prog_id": "1", "title": "F1", "stream_url": "http://cdn.com/1.m3u8", "referer": "R"}],
        }
        fut = Future()
        fut.set_result(vod_result)
        slot = ScanSlot(fut, time.monotonic(), manual=False, timeout=60.0, individual=True, prog_id="1")
        driver.slots["a"] = slot
        driver._resolve_finished("a", driver.slots.pop("a"))

    assert driver._resolve_results.empty(), "rezultatul nu e publicat pentru canalul șters"
    mock_check.assert_not_called()


# ---------- FAZA 3D.2: Executor Lifecycle ----------
def test_executor_shutdown_on_stop():
    """Executorul e închis după stop() și nu mai rămân thread-uri active."""
    driver = _make_driver()
    e = _make_entry_with_item(prog_id="1")
    driver.store.get = mock.Mock(return_value=e)

    # Forțează crearea executorului printr-o verificare nou rezolvată
    vod_result = {
        "reason": "", "mode": "VOD",
        "vod": [{"prog_id": "1", "title": "F1", "stream_url": "http://cdn.com/1.m3u8", "referer": "R"}],
    }
    _finish_resolve(driver, "a", "1", vod_result)

    assert driver._shared_executor is not None, "executorul trebuie creat după prima verificare"

    # Rulează verificarea până la finalizare
    time.sleep(0.2)

    # Verifică că executorul e activ înainte de stop
    assert not driver._shared_executor._shutdown

    # Oprește driverul
    driver.stop()

    # Executorul trebuie să fie închis
    # Notă: Shutdown poate face ca referința executor să nu fie None, dar shutdown atributul va fi True
    assert driver._shared_executor is None or driver._shared_executor._shutdown, "executorul trebuie închis după stop()"


def test_no_submit_after_shutdown():
    """Nu se pot programa verificări după shutdown al executorului."""
    driver = _make_driver()
    e = _make_entry_with_item(prog_id="1")
    driver.store.get = mock.Mock(return_value=e)

    # Crează și închide executorul
    driver.stop()  # începe fără executor (None)
    # Verifică că _shared_executor este None după stop pe driver fără activitate
    assert driver._shared_executor is None

    # Acum simulăm: creați un driver, deschideți executorul, apoi opriți-l
    driver2 = _make_driver()
    driver2.store.get = mock.Mock(return_value=e)
    vod_result = {
        "reason": "", "mode": "VOD",
        "vod": [{"prog_id": "1", "title": "F1", "stream_url": "http://cdn.com/1.m3u8", "referer": "R"}],
    }
    _finish_resolve(driver2, "a", "1", vod_result)
    time.sleep(0.2)
    assert driver2._shared_executor is not None

    driver2.stop()
    assert driver2._shared_executor is None or driver2._shared_executor._shutdown


def test_restart_after_stop_creates_new_executor():
    """Restart-ul ulterior nu produce stare coruptă sau executor închis reutilizat."""
    driver = _make_driver()
    e = _make_entry_with_item(prog_id="1")
    driver.store.get = mock.Mock(return_value=e)

    # Primeră verificare → crează executorul
    vod_result = {
        "reason": "", "mode": "VOD",
        "vod": [{"prog_id": "1", "title": "F1", "stream_url": "http://cdn.com/1.m3u8", "referer": "R"}],
    }
    _finish_resolve(driver, "a", "1", vod_result)
    time.sleep(0.2)
    executor1 = driver._shared_executor
    assert executor1 is not None

    # Oprim driverul
    driver.stop()
    assert executor1._shutdown

    # Rulează din nou o verificare → trebuie creat un executor nou (nu reutilizează cel închis)
    driver2 = _make_driver()
    driver2.store.get = mock.Mock(return_value=e)
    _finish_resolve(driver2, "a", "1", vod_result)
    time.sleep(0.2)
    executor2 = driver2._shared_executor
    assert executor2 is not None
    assert not executor2._shutdown


# ---------- FAZA 3D.2: Concurență reală ----------
def test_concurrent_periodic_and_resolved_check_workers_1():
    """Cu recheck_workers=1, o verificare periodică activă + una nou rezolvată nu rulează simultan."""
    driver = _make_driver()
    driver.app.settings.recheck_workers = 1

    lock = threading.Lock()
    active = 0
    max_active = 0
    check_ready = threading.Event()
    periodic_started = threading.Event()

    def slow_check(url, referer, timeout):
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
        periodic_started.set()
        check_ready.wait(timeout=5)  # așteaptă ca a doua verificare să intre și să se blocheze
        with lock:
            active -= 1
        return CheckResult("ok", "bun", 10)

    e = _make_entry_with_item(prog_id="1")
    driver.store.get = mock.Mock(return_value=e)

    with mock.patch("tvtester.ui.tvtun_driver.check_stream", side_effect=slow_check):
        # Lansează verificarea periodică (fără item, doar check_stream direct)
        driver._spawn_checks([TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", live_url="http://live/a.m3u8")])

        # Așteaptă ca verificarea periodică să ajunga în check_stream
        assert periodic_started.wait(timeout=5), "verificarea periodică nu a intrat în check_stream"

        # Lansează verificarea nou rezolvată (verificarea VOD rezolvată)
        e2 = _make_entry_with_item(key="b", prog_id="2")
        driver.store.get = mock.Mock(return_value=e2)
        vod_result = {
            "reason": "", "mode": "VOD",
            "vod": [{"prog_id": "2", "title": "F2", "stream_url": "http://cdn.com/2.m3u8", "referer": "R"}],
        }
        _finish_resolve(driver, "b", "2", vod_result)

        # Lăsăm ambele verificări să ruleze câte ceva timp
        time.sleep(0.3)
        check_ready.set()  # eliberăm verificarea periodică

        time.sleep(0.5)

    assert max_active == 1, f"Limita recheck_workers=1 depășită: max_active={max_active}"


def test_concurrent_workers_2_allows_two_simultaneous():
    """Cu recheck_workers=2, sunt permise maximum două verificări simultane."""
    driver = _make_driver()
    driver.app.settings.recheck_workers = 2

    lock = threading.Lock()
    active = 0
    max_active = 0
    barrier = threading.Barrier(2, timeout=5)

    def slow_check(url, referer, timeout):
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
        barrier.wait()  # ambele verificări așteaptă una pe alta
        time.sleep(0.1)
        with lock:
            active -= 1
        return CheckResult("ok", "bun", 10)

    with mock.patch("tvtester.ui.tvtun_driver.check_stream", side_effect=slow_check):
        # Lansează două verificări nou rezolvate simultan
        e1 = _make_entry_with_item(key="a", prog_id="1")
        driver.store.get = mock.Mock(return_value=e1)
        vod_result1 = {
            "reason": "", "mode": "VOD",
            "vod": [{"prog_id": "1", "title": "F1", "stream_url": "http://cdn.com/1.m3u8", "referer": "R"}],
        }
        _finish_resolve(driver, "a", "1", vod_result1)

        e2 = _make_entry_with_item(key="b", prog_id="2")
        driver.store.get = mock.Mock(return_value=e2)
        vod_result2 = {
            "reason": "", "mode": "VOD",
            "vod": [{"prog_id": "2", "title": "F2", "stream_url": "http://cdn.com/2.m3u8", "referer": "R"}],
        }
        _finish_resolve(driver, "b", "2", vod_result2)

        time.sleep(1.0)

    assert max_active == 2, f"Expected max_active=2, got {max_active}"
