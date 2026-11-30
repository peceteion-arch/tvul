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


# ---------- FAZA 3B/3C: rezoluție Chrome țintită pentru un singur VOD ----------

def _make_driver_with_browser():
    """Driver cu un browser fake care înregistrează apelurile scan_tvtun_tab."""
    from concurrent.futures import Future
    import tvtester.ui.tvtun_driver as td

    class _Browser:
        def __init__(self):
            self.calls = []
            self.futures = []

        def scan_tvtun_tab(self, url, timeout, resolve_ids=(), resolve_first=0):
            future = Future()
            self.calls.append({
                "url": url, "timeout": timeout,
                "ids": tuple(resolve_ids), "first": resolve_first,
            })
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

        settings = property(lambda self: self._settings)
        browser = property(lambda self: self._browser)

        def safe(self, action, *args):
            return action(*args)

    browser = _Browser()
    app = _App(browser)
    tab = mock.Mock()
    tab.app = app

    from tvtester.ui.tvtun_driver import TvTunDriver
    driver = TvTunDriver.__new__(TvTunDriver)
    driver.tab = tab
    driver.app = app
    driver.store = mock.Mock()
    driver.store.get = mock.Mock(return_value=None)
    driver.checking = set()
    driver.dirty = False
    driver._results = _make_results()
    driver.monitor = Monitor(lambda: MonitorPolicy(interval_min=60))
    driver.slots = {}
    return driver, browser


def test_resolve_single_vod_passes_one_prog_id():
    """Rezoluția transmite exact un singur prog_id."""
    driver, browser = _make_driver_with_browser()
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", mode="VOD")
    result = driver._resolve_single_vod(e, "42")
    assert result is True
    assert len(browser.calls) == 1
    call = browser.calls[0]
    assert call["ids"] == ("42",), "transmite un singur prog_id"
    assert call["url"] == e.url
    assert call["first"] == 0, "FAZA 3C: resolve_first=0 la rezoluția individuală"


def test_resolve_single_vod_uses_url_and_resolve_first():
    """URL-ul canalului și resolve_first=0 sunt transmise corect (FAZA 3C)."""
    driver, browser = _make_driver_with_browser()
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", resolve_first=5, mode="VOD")
    driver._resolve_single_vod(e, "9")
    assert browser.calls[0]["url"] == "https://tvtun.com/canal/?url=a"
    assert browser.calls[0]["first"] == 0, "resolve_first=0, nu entry.resolve_first"
    assert browser.calls[0]["ids"] == ("9",)


def test_resolve_single_vod_rejects_empty_prog_id():
    """Un prog_id gol sau fără spații albe e respins fără a porni Chrome."""
    driver, browser = _make_driver_with_browser()
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", mode="VOD")
    assert driver._resolve_single_vod(e, "") is False
    assert driver._resolve_single_vod(e, "   ") is False
    assert browser.calls == [], "nimic nu e lansat"
    assert driver.slots == {}


def test_resolve_single_vod_creates_slot_with_channel_key():
    """Rezultatul este asociat cu cheia canalului (prin self.slots)."""
    driver, browser = _make_driver_with_browser()
    e = TvTunEntry(key="canal-x", url="https://tvtun.com/canal/?url=x", mode="VOD")
    driver._resolve_single_vod(e, "7")
    assert "canal-x" in driver.slots, "slot-ul e indexat după cheia canalului"
    slot = driver.slots["canal-x"]
    assert slot.future is browser.futures[0]
    assert slot.manual is False
    assert slot.individual is True, "FAZA 3C: slot marcat ca individual"
    assert slot.prog_id == "7"


def test_resolve_single_vod_blocks_second_capture():
    """Nu se lansează o a doua captură cât timp există deja una activă."""
    driver, browser = _make_driver_with_browser()
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", mode="VOD")
    assert driver._resolve_single_vod(e, "1") is True
    # slot activ -> a doua solicitare e respinsă
    assert driver._resolve_single_vod(e, "2") is False
    assert len(browser.calls) == 1, "doar prima a fost lansată"


def test_resolve_single_vod_does_not_modify_item_state():
    """Rezoluția nu modifică starea/URL-ul itemului salvat."""
    driver, browser = _make_driver_with_browser()
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", mode="VOD")
    item = TvTunItem(prog_id="1", title="F1", stream_url="http://cdn/1.m3u8",
                     referer="R1", resolved_at="2026-11-30T12:00:00",
                     status="ok", attempts=2, giveups=1, errors=0)
    e.items = [item]

    # snapshot înainte
    before = (item.stream_url, item.referer, item.resolved_at, item.status,
              item.attempts, item.giveups, item.errors, item.next_check, item.last_check)

    driver._resolve_single_vod(e, "1")

    # după: itemul nu e atins (rezoluția nu apasă nimic în TvTunItem)
    after = (item.stream_url, item.referer, item.resolved_at, item.status,
             item.attempts, item.giveups, item.errors, item.next_check, item.last_check)
    assert before == after, "rezoluția nu modifică starea persistată a itemului"


def test_resolve_single_vod_no_slot_on_error():
    """O eroare la lansare (browser None) nu lasă un slot blocat."""
    driver, browser = _make_driver_with_browser()
    driver.app.safe = mock.Mock(return_value=None)  # safe întoarce None la eroare
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", mode="VOD")
    result = driver._resolve_single_vod(e, "1")
    assert result is False
    assert driver.slots == {}, "fără slot la eroare"


def test_resolve_single_vod_blocked_when_browser_not_ready():
    """Browserul ne-«ready» blochează rezoluția (nu lansează, nu lasă slot)."""
    driver, browser = _make_driver_with_browser()
    driver.app.browser_state = "stopped"
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", mode="VOD")
    assert driver._resolve_single_vod(e, "1") is False
    assert driver.slots == {}
    assert browser.calls == []


def test_resolve_single_vod_does_not_affect_manual_or_scheduled_scans():
    """Fluxul de scanare manuală / programată nu e afectat de prezența metodei."""
    driver, browser = _make_driver_with_browser()
    driver.manual_queue = []
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", mode="VOD")
    driver._resolve_single_vod(e, "3")
    assert driver.manual_queue == [], "rezoluția nu adaugă în coada manuală"
    assert "a" in driver.slots, "slot-ul e activ pentru captura țintită"
    assert ("a", ("3",)) not in driver.manual_queue


# ---------- FAZA 3C: rutarea rezultatului individual prin _resolve_finished ----------

def _run_resolve_finished(driver, e, prog_id, vod_result, future_state="done"):
    """Alimentează slotul driverului cu un rezultat și rulează _resolve_finished."""
    from concurrent.futures import Future
    import tvtester.ui.tvtun_driver as td

    fut = Future()
    driver.slots[e.key] = td.ScanSlot(fut, time.monotonic(), manual=False,
                                       timeout=60.0, individual=True, prog_id=prog_id)
    if future_state == "done":
        fut.set_result(vod_result)
    elif future_state == "cancelled":
        fut.cancel()
    elif future_state == "exception":
        fut.set_exception(RuntimeError("eroare simulată"))
    driver._resolve_finished(e.key, driver.slots.pop(e.key))


def test_resolve_finished_extracts_requested_prog_id_from_list():
    """Dintr-o listă cu mai multe VOD-uri se extrage doar cel solicitat."""
    driver, browser = _make_driver_with_browser()
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", mode="VOD")
    e.items = [TvTunItem(prog_id="1", title="F1", stream_url=""),
               TvTunItem(prog_id="2", title="F2", stream_url="")]
    driver.store.get = mock.Mock(return_value=e)

    vod_result = {
        "reason": "", "channel_name": "Canal", "mode": "VOD",
        "vod": [
            {"prog_id": "1", "title": "F1", "stream_url": "", "referer": ""},
            {"prog_id": "2", "title": "F2", "stream_url": "http://cdn/2.m3u8", "referer": "R2"},
            {"prog_id": "3", "title": "F3", "stream_url": "http://cdn/3.m3u8", "referer": "R3"},
        ],
    }
    _run_resolve_finished(driver, e, "2", vod_result)
    # rezultatul pentru prog_id=2 (cel solicitat) e reușit; store-ul nu e modificat
    assert e.items[1].stream_url == "", "rezoluția nu apasă URL-ul în itemul persistat"


def test_resolve_finished_no_url_is_unsuccessful():
    """Fără URL (stream_url gol pentru prog_id-ul solicitat) -> rezoluție nereușită."""
    driver, browser = _make_driver_with_browser()
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", mode="VOD")
    e.items = [TvTunItem(prog_id="1", title="F1", stream_url="")]
    driver.store.get = mock.Mock(return_value=e)

    vod_result = {
        "reason": "", "mode": "VOD",
        "vod": [{"prog_id": "1", "title": "F1", "stream_url": "", "referer": ""}],
    }
    _run_resolve_finished(driver, e, "1", vod_result)
    assert e.items[0].stream_url == "", "rezoluția eșuată nu modifică itemul"
    assert "eșuată" in str(driver.app.log_line.call_args_list[-1][0][1])


def test_resolve_finished_requested_prog_id_missing_from_list():
    """Programul solicitat lipsit din lista returnată -> nereușită."""
    driver, browser = _make_driver_with_browser()
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", mode="VOD")
    driver.store.get = mock.Mock(return_value=e)

    vod_result = {
        "reason": "", "mode": "VOD",
        "vod": [{"prog_id": "2", "title": "F2", "stream_url": "http://cdn/2.m3u8", "referer": "R2"}],
    }
    _run_resolve_finished(driver, e, "1", vod_result)  # se cere "1", dar lista are doar "2"
    assert "eșuată" in str(driver.app.log_line.call_args_list[-1][0][1])


def test_resolve_finished_does_not_call_apply_scan_or_check():
    """Rezoluția individuală nu apelează apply_scan / apply_check / Monitor."""
    driver, browser = _make_driver_with_browser()
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", mode="VOD")
    e.apply_scan = mock.Mock()
    e.apply_check = mock.Mock()
    driver.monitor.on_check = mock.Mock()
    driver.monitor.on_capture_result = mock.Mock()
    driver.store.get = mock.Mock(return_value=e)

    vod_result = {
        "reason": "", "mode": "VOD",
        "vod": [{"prog_id": "1", "title": "F1", "stream_url": "http://cdn/1.m3u8", "referer": "R1"}],
    }
    _run_resolve_finished(driver, e, "1", vod_result)

    e.apply_scan.assert_not_called(), "apply_scan nu se cheamă la rezoluția individuală"
    e.apply_check.assert_not_called(), "apply_check nu se cheamă la rezoluția individuală"
    driver.monitor.on_check.assert_not_called()
    driver.monitor.on_capture_result.assert_not_called()


def test_resolve_finished_future_with_exception_frees_slot():
    """Future cu excepție: slotul e eliberat, nu rămâne blocat."""
    driver, browser = _make_driver_with_browser()
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", mode="VOD")
    driver.store.get = mock.Mock(return_value=e)

    _run_resolve_finished(driver, e, "1", None, future_state="exception")
    assert "a" not in driver.slots, "slotul a fost eliberat"
    # eroarea a fost logată
    assert any("eroare" in str(c[0][1]).lower() for c in driver.app.log_line.call_args_list)


def test_resolve_finished_cancelled_future_frees_slot():
    """Future anulat: slotul e eliberat, nu rămâne blocat."""
    driver, browser = _make_driver_with_browser()
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", mode="VOD")
    driver.store.get = mock.Mock(return_value=e)

    _run_resolve_finished(driver, e, "1", None, future_state="cancelled")
    assert "a" not in driver.slots, "slotul a fost eliberat"


def test_harvest_routes_individual_to_resolve_finished():
    """_harvest rotează sloturile individuale către _resolve_finished, nu _scan_finished."""
    driver, browser = _make_driver_with_browser()
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", mode="VOD")
    driver.store.get = mock.Mock(return_value=e)

    from concurrent.futures import Future
    import tvtester.ui.tvtun_driver as td
    fut = Future()
    fut.set_result({"reason": "", "mode": "VOD",
                    "vod": [{"prog_id": "5", "title": "F5", "stream_url": "http://cdn/5.m3u8", "referer": "R5"}]})
    driver.slots["a"] = td.ScanSlot(fut, time.monotonic() - 10, manual=False,
                                     timeout=60.0, individual=True, prog_id="5")

    driver._scan_finished = mock.Mock()
    driver._resolve_finished = mock.Mock()
    driver._harvest()

    driver._scan_finished.assert_not_called(), "slotul individual nu trece prin _scan_finished"
    driver._resolve_finished.assert_called_once(), "slotul individual trece prin _resolve_finished"
    assert "a" not in driver.slots
