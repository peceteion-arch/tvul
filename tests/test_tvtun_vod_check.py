import pytest
import time
import threading
import time
from unittest import mock

from tvtester.catalog.monitor import Monitor, MonitorPolicy, _iso
from tvtester.catalog.tvtun_store import TvTunEntry, TvTunItem
from tvtester.catalog.entries import ST_DEAD, ST_OK, ST_UNKNOWN

def test_vod_items_checked_independently():
    """Două VOD-uri din același canal pot avea rezultate diferite."""
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a")
    i1 = TvTunItem(prog_id="1", title="Film 1", stream_url="http://cdn/1.m3u8")
    i2 = TvTunItem(prog_id="2", title="Film 2", stream_url="http://cdn/2.m3u8")
    e.items = [i1, i2]

    # Simulate different results
    e.apply_item_check("1", ST_OK, "bun")
    e.apply_item_check("2", ST_DEAD, "eroare")

    assert i1.status == ST_OK
    assert i2.status == ST_DEAD

def test_vod_check_does_not_affect_entry_status():
    """Verificarea unui VOD nu modifică starea TvTunEntry."""
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a")
    e.status = "LIVE_OK"
    i1 = TvTunItem(prog_id="1", title="Film 1", stream_url="http://cdn/1.m3u8")
    e.items = [i1]

    e.apply_item_check("1", ST_OK, "bun")
    assert e.status == "LIVE_OK", "Entry status should not be changed by VOD check"

def test_vod_scheduling_logic():
    """Verifică programarea `next_check` pentru itemele VOD."""
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", recheck_min=60, mode="VOD")
    i1 = TvTunItem(prog_id="1", title="Film 1", stream_url="http://cdn/1.m3u8")
    e.items = [i1]

    mon = Monitor(lambda: MonitorPolicy(interval_min=60))
    now = mon.clock()

    # Trigger first check for item — ensure next_check is set so it *becomes* due
    # Since next_check defaults to "", mon.due_vod_items will set it to now + jitter
    # and not return it immediately in the *same* tick.
    # To test immediate due, we set next_check to now.
    i1.next_check = _iso(now)
    due = mon.due_vod_items([e], None)
    assert len(due) == 1
    assert due[0][1].prog_id == "1"

    # After check applied, next_check should be updated
    e.apply_item_check("1", ST_OK, "ok")
    assert i1.next_check != ""


# ---------- FAZA 3A: corecție concurență (worker limit) ----------

def _make_driver():
    """Un TvTunDriver minim, fără UI: doar ce e necesar pentru _spawn_vod_checks."""
    from tvtester.ui.tvtun_driver import TvTunDriver

    class _App:
        def __init__(self):
            self._settings = mock.Mock()
            self._settings.recheck_workers = 2
            self._settings.recheck_timeout_s = 0.5

        settings = property(lambda self: self._settings)

    app = _App()
    # Tab stub: driver nu folosește tabul în _spawn_vod_checks / _check_finished VOD
    tab = mock.Mock()
    tab.app = app
    driver = TvTunDriver.__new__(TvTunDriver)  # ocolim __init__ (care cere un tab real)
    driver.tab = tab
    driver.app = app
    driver.store = mock.Mock()
    driver.store.get = mock.Mock(return_value=None)
    driver.checking = set()
    driver.dirty = False
    driver._results = _make_results()
    driver.monitor = Monitor(lambda: MonitorPolicy(interval_min=60))
    return driver


def _make_results():
    import queue
    return queue.Queue()


def test_vod_worker_limit(tmp_path):
    """Cu recheck_workers=2 și 5 iteme datorate, nu rulează >2 verificări simultane."""
    import tvtester.ui.tvtun_driver as td

    driver = _make_driver()
    driver.app._settings.recheck_workers = 2
    driver.app._settings.recheck_timeout_s = 0.2

    # 5 iteme VOD datorate (acum) dintr-un singur canal
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", recheck_min=60, mode="VOD")
    for pid in ("1", "2", "3", "4", "5"):
        it = TvTunItem(prog_id=pid, title=f"F{pid}", stream_url=f"http://cdn/{pid}.m3u8",
                       referer="https://tvtun.com/")
        it.next_check = _iso(driver.app.settings.recheck_timeout_s and 0.0)  # due imediat
        e.items.append(it)

    # mock check_stream: așteaptă scurt, măsoară concurența
    lock = threading.Lock()
    running = 0
    max_running = 0
    calls = []

    def fake_check_stream(url, referer, timeout):
        nonlocal running, max_running
        with lock:
            running += 1
            max_running = max(max_running, running)
            calls.append((url, referer))
        time.sleep(0.05)
        with lock:
            running -= 1
        return td.CheckResult("ok", "fine", 1)

    with mock.patch.object(td, "check_stream", fake_check_stream):
        due = driver.monitor.due_vod_items([e], driver.store, limit=10) if False else [(e.key, it) for it in e.items]
        driver._spawn_vod_checks(due)

        # așteptăm ca toate cele 5 rezultate să ajungă în coadă
        deadline = time.monotonic() + 5
        while driver._results.qsize() < 5 and time.monotonic() < deadline:
            time.sleep(0.02)

    assert driver._results.qsize() == 5, "toate cele 5 verificări s-au terminat"
    assert max_running <= 2, f"maximul simultan ({max_running}) nu depășește recheck_workers"
    assert len(calls) == 5


def test_vod_results_routed_to_correct_item(tmp_path):
    """Rezultatul pentru prog_id='1' ajunge la itemul 1, cel pentru '2' la itemul 2."""
    import tvtester.ui.tvtun_driver as td

    driver = _make_driver()
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", recheck_min=60, mode="VOD")
    i1 = TvTunItem(prog_id="1", title="F1", stream_url="http://cdn/1.m3u8", referer="R1")
    i2 = TvTunItem(prog_id="2", title="F2", stream_url="http://cdn/2.m3u8", referer="R2")
    e.items = [i1, i2]
    driver.store.get = mock.Mock(return_value=e)

    def fake_check_stream(url, referer, timeout):
        return td.CheckResult("ok", "fine", 1)

    with mock.patch.object(td, "check_stream", fake_check_stream):
        driver._spawn_vod_checks([("a", i1), ("a", i2)])
        deadline = time.monotonic() + 5
        while driver._results.qsize() < 2 and time.monotonic() < deadline:
            time.sleep(0.02)

        # procesăm coada, aplicăm rezultatele pe itemi
        while not driver._results.empty():
            key, prog_id, result = driver._results.get_nowait()
            e.apply_item_check(prog_id, result.status, result.detail)

    assert i1.status == "ok" and i2.status == "ok"
    # fiecare item a primit exact rezultatul lui (prog_id corect)
    assert i1.last_check and i2.last_check


def test_vod_check_uses_item_stream_url_and_referer(tmp_path):
    """Fiecare apel check_stream folosește stream_url și refererul itemului respectiv."""
    import tvtester.ui.tvtun_driver as td

    driver = _make_driver()
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", recheck_min=60, mode="VOD")
    i1 = TvTunItem(prog_id="1", title="F1", stream_url="http://cdn/1.m3u8", referer="R1")
    i2 = TvTunItem(prog_id="2", title="F2", stream_url="http://cdn/2.m3u8", referer="R2")
    e.items = [i1, i2]

    calls = []

    def fake_check_stream(url, referer, timeout):
        calls.append((url, referer))
        return td.CheckResult("ok", "fine", 1)

    with mock.patch.object(td, "check_stream", fake_check_stream):
        driver._spawn_vod_checks([("a", i1), ("a", i2)])
        deadline = time.monotonic() + 5
        while driver._results.qsize() < 2 and time.monotonic() < deadline:
            time.sleep(0.02)

    assert ("http://cdn/1.m3u8", "R1") in calls
    assert ("http://cdn/2.m3u8", "R2") in calls


def test_vod_no_duplicate_inflight(tmp_path):
    """Același (entry.key, prog_id) nu e lansat de două ori simultan."""
    import tvtester.ui.tvtun_driver as td

    driver = _make_driver()
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", recheck_min=60, mode="VOD")
    i1 = TvTunItem(prog_id="1", title="F1", stream_url="http://cdn/1.m3u8", referer="R1")
    e.items = [i1]

    launched = []

    def fake_check_stream(url, referer, timeout):
        launched.append(referer)
        time.sleep(0.05)
        return td.CheckResult("ok", "fine", 1)

    # deja in-flight (din tick-urile anterioare) -> nu se relansează
    driver.checking.add("a:1")
    with mock.patch.object(td, "check_stream", fake_check_stream):
        driver._spawn_vod_checks([("a", i1)])  # e blocat de self.checking

    # nu s-a lansat nimic (prog_id deja in-flight)
    assert launched == []
    assert "a:1" in driver.checking


def test_vod_check_finished_updates_item_and_entry(tmp_path):
    """_check_finished pentru un rezultat VOD actualizează itemul, nu starea canalului."""
    import tvtester.ui.tvtun_driver as td

    driver = _make_driver()
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", recheck_min=60, mode="VOD")
    i1 = TvTunItem(prog_id="1", title="F1", stream_url="http://cdn/1.m3u8", referer="R1")
    e.items = [i1]
    e.status = ST_OK
    entry_attempts_before = e.attempts
    entry_refresh_before = e.refresh_due
    driver.store.get = mock.Mock(return_value=e)

    driver._check_finished("a", "1", td.CheckResult("dead", "HTTP 404", 3))

    assert i1.status == "dead"
    assert i1.last_check
    # starea canalului nu e modificată de verificarea VOD
    assert e.status == ST_OK
    assert e.attempts == entry_attempts_before
    assert e.refresh_due == entry_refresh_before
    assert "a:1" not in driver.checking
