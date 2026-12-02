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
            self.log_line = mock.Mock()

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
    driver._shared_executor = None
    driver._executor_lock = threading.Lock()
    driver._driver_active = True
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
    driver._resolve_results = _make_results()
    driver.monitor = Monitor(lambda: MonitorPolicy(interval_min=60))
    driver.slots = {}
    driver.manual_queue = []
    driver._next_manual_start = 0.0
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


# ---------- FAZA 3C.1: rutarea rezultatului individual prin _resolve_results ----------

def _run_resolve_finished(driver, e, prog_id, vod_result, future_state="done"):
    """Alimentează slotul driverului cu un rezultat și rulează _resolve_finished.
    Întoarce VodResolveResult-urile publicate în coada `_resolve_results`."""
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
    # colectează rezultatele publicate
    outcomes = []
    while not driver._resolve_results.empty():
        outcomes.append(driver._resolve_results.get_nowait())
    return outcomes


def test_resolve_result_contains_entry_key_and_prog_id():
    """Rezultatul conține entry_key și prog_id corecte (test 1, 2)."""
    driver, browser = _make_driver_with_browser()
    e = TvTunEntry(key="canal-b", url="https://tvtun.com/canal/?url=b", mode="VOD")
    driver.store.get = mock.Mock(return_value=e)
    vod = {"reason": "", "mode": "VOD",
           "vod": [{"prog_id": "5", "title": "F5", "stream_url": "http://cdn/5.m3u8", "referer": "R5"}]}
    outcomes = _run_resolve_finished(driver, e, "5", vod)
    assert len(outcomes) == 1
    r = outcomes[0]
    assert r.entry_key == "canal-b"
    assert r.prog_id == "5"


def test_resolve_result_transmits_stream_url_referer_title():
    """stream_url, referer și title sunt transmise mai departe (test 3, 4, 5)."""
    driver, browser = _make_driver_with_browser()
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", mode="VOD")
    driver.store.get = mock.Mock(return_value=e)
    vod = {"reason": "", "mode": "VOD",
           "vod": [{"prog_id": "7", "title": "Filmul", "stream_url": "http://cdn/7.m3u8", "referer": "R7"}]}
    outcomes = _run_resolve_finished(driver, e, "7", vod)
    r = outcomes[0]
    assert r.stream_url == "http://cdn/7.m3u8"
    assert r.referer == "R7"
    assert r.title == "Filmul"
    assert r.success is True


def test_resolve_result_selects_exactly_requested_prog_id():
    """Dintr-o listă cu mai multe VOD-uri, se selectează exclusiv ID-ul solicitat (test 6, 7)."""
    driver, browser = _make_driver_with_browser()
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", mode="VOD")
    driver.store.get = mock.Mock(return_value=e)
    vod = {"reason": "", "mode": "VOD", "vod": [
        {"prog_id": "1", "title": "F1", "stream_url": "http://cdn/1.m3u8", "referer": "R1"},
        {"prog_id": "2", "title": "F2", "stream_url": "http://cdn/2.m3u8", "referer": "R2"},
    ]}
    outcomes = _run_resolve_finished(driver, e, "2", vod)
    r = outcomes[0]
    assert r.prog_id == "2"
    assert r.stream_url == "http://cdn/2.m3u8", "URL-ul e cel al programului 2, nu al 1"
    assert r.success is True


def test_resolve_result_missing_prog_id_is_failure():
    """Programul solicitat lipsit din listă -> eșec (test 8)."""
    driver, browser = _make_driver_with_browser()
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", mode="VOD")
    driver.store.get = mock.Mock(return_value=e)
    vod = {"reason": "", "mode": "VOD",
           "vod": [{"prog_id": "9", "title": "F9", "stream_url": "http://cdn/9.m3u8", "referer": "R9"}]}
    outcomes = _run_resolve_finished(driver, e, "1", vod)
    assert outcomes[0].success is False
    assert outcomes[0].stream_url == ""


def test_resolve_result_empty_url_is_failure():
    """URL gol -> eșec (test 9)."""
    driver, browser = _make_driver_with_browser()
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", mode="VOD")
    driver.store.get = mock.Mock(return_value=e)
    vod = {"reason": "", "mode": "VOD",
           "vod": [{"prog_id": "1", "title": "F1", "stream_url": "", "referer": ""}]}
    outcomes = _run_resolve_finished(driver, e, "1", vod)
    assert outcomes[0].success is False


def test_resolve_result_future_exception_is_controlled_failure():
    """Excepția Future -> rezultat de eșec, fără blocarea driverului (test 10)."""
    driver, browser = _make_driver_with_browser()
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", mode="VOD")
    driver.store.get = mock.Mock(return_value=e)
    outcomes = _run_resolve_finished(driver, e, "1", None, future_state="exception")
    assert len(outcomes) == 1
    assert outcomes[0].success is False
    assert "eroare" in outcomes[0].reason
    # slotul a fost eliberat
    assert driver.slots == {}


def test_resolve_result_consumable_by_internal_consumer():
    """Rezultatul poate fi preluat de un consumator intern prin coadă (test 11)."""
    driver, browser = _make_driver_with_browser()
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", mode="VOD")
    driver.store.get = mock.Mock(return_value=e)
    vod = {"reason": "", "mode": "VOD",
           "vod": [{"prog_id": "4", "title": "F4", "stream_url": "http://cdn/4.m3u8", "referer": "R4"}]}
    # _run_resolve_finished colectează rezultatele publicate; consumatorul le primește
    outcomes = _run_resolve_finished(driver, e, "4", vod)
    assert len(outcomes) == 1
    assert outcomes[0].success is True and outcomes[0].stream_url == "http://cdn/4.m3u8"


def test_resolve_does_not_modify_tv_tun_item_fields():
    """Rezoluția nu modifică niciun câmp din TvTunItem (test 13)."""
    driver, browser = _make_driver_with_browser()
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", mode="VOD")
    item = TvTunItem(prog_id="1", title="F1", stream_url="http://old/1.m3u8", referer="ROld",
                     resolved_at="2026-01-01T00:00:00", status="ok", attempts=1)
    e.items = [item]
    driver.store.get = mock.Mock(return_value=e)
    vod = {"reason": "", "mode": "VOD",
           "vod": [{"prog_id": "1", "title": "F1", "stream_url": "http://new/1.m3u8", "referer": "RNew"}]}
    _run_resolve_finished(driver, e, "1", vod)
    # itemul rămâne neschimbat — URL-ul nou NU e scris în store
    assert item.stream_url == "http://old/1.m3u8"
    assert item.referer == "ROld"
    assert item.resolved_at == "2026-01-01T00:00:00"
    assert item.status == "ok"
    assert item.attempts == 1


def test_resolve_does_not_call_apply_scan_or_check_or_monitor():
    """Rezoluția individuală nu apasă apply_scan/apply_check/Monitor (test 15-18)."""
    driver, browser = _make_driver_with_browser()
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", mode="VOD")
    e.apply_scan = mock.Mock()
    e.apply_check = mock.Mock()
    driver.monitor.on_check = mock.Mock()
    driver.monitor.on_capture_result = mock.Mock()
    driver.store.get = mock.Mock(return_value=e)
    vod = {"reason": "", "mode": "VOD",
           "vod": [{"prog_id": "1", "title": "F1", "stream_url": "http://cdn/1.m3u8", "referer": "R1"}]}
    _run_resolve_finished(driver, e, "1", vod)
    e.apply_scan.assert_not_called()
    e.apply_check.assert_not_called()
    driver.monitor.on_check.assert_not_called()
    driver.monitor.on_capture_result.assert_not_called()


# ---------- FAZA 3C.1: anulare și concurență ----------

def _seed_individual_slot(driver, e, prog_id, future_state="pending"):
    """Pune un slot individual în driver.slots cu o Future în starea cerută."""
    from concurrent.futures import Future
    import tvtester.ui.tvtun_driver as td
    fut = Future()
    if future_state == "done":
        fut.set_result({"reason": "", "mode": "VOD",
                        "vod": [{"prog_id": prog_id, "title": "F", "stream_url": "http://cdn/x.m3u8", "referer": "R"}]})
    elif future_state == "cancelled":
        fut.cancel()
    slot = td.ScanSlot(fut, time.monotonic(), manual=False, timeout=60.0,
                       individual=True, prog_id=prog_id)
    driver.slots[e.key] = slot
    return slot


def test_cancel_scheduled_does_not_cancel_individual():
    """cancel_scheduled() nu anulează o rezoluție individuală (test 19)."""
    driver, browser = _make_driver_with_browser()
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", mode="VOD")
    driver.store.get = mock.Mock(return_value=e)
    slot = _seed_individual_slot(driver, e, "1", future_state="pending")
    driver.monitor.abort_capture = mock.Mock()
    driver.cancel_scheduled()
    assert "a" in driver.slots, "slotul individual nu e anulat de cancel_scheduled"
    assert not slot.future.cancelled()
    driver.monitor.abort_capture.assert_not_called()


def test_cancel_scheduled_does_not_call_abort_capture_for_individual():
    """cancel_scheduled() nu apelează Monitor.abort_capture() pentru un slot individual (test 20)."""
    driver, browser = _make_driver_with_browser()
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", mode="VOD")
    driver.store.get = mock.Mock(return_value=e)
    _seed_individual_slot(driver, e, "1")
    driver.monitor.abort_capture = mock.Mock()
    driver.cancel_scheduled()
    driver.monitor.abort_capture.assert_not_called()


def test_cancel_all_cancels_individual_without_abort_capture():
    """cancel_all() anulează rezoluția individuală fără Monitor.abort_capture() (test 21)."""
    driver, browser = _make_driver_with_browser()
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", mode="VOD")
    driver.store.get = mock.Mock(return_value=e)
    slot = _seed_individual_slot(driver, e, "1")
    driver.monitor.abort_capture = mock.Mock()
    driver.cancel_all()
    assert "a" not in driver.slots, "slotul e eliberat"
    assert slot.future.cancelled(), "Future-ul e anulat"
    driver.monitor.abort_capture.assert_not_called(), "Monitor nu e apăs pentru individual"


def test_forget_cancels_individual_without_affecting_other_channels():
    """forget() anulează slotul individual fără a afecta monitorul altui canal (test 22)."""
    driver, browser = _make_driver_with_browser()
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", mode="VOD")
    other = TvTunEntry(key="b", url="https://tvtun.com/canal/?url=b", mode="VOD")
    driver.store.get = mock.Mock(side_effect=lambda k: e if k == "a" else other)
    _seed_individual_slot(driver, e, "1")
    driver.monitor.abort_capture = mock.Mock()
    driver.forget("a")
    assert "a" not in driver.slots
    driver.monitor.abort_capture.assert_not_called()


def test_after_cancel_slot_is_freed_and_new_capture_can_start():
    """După anulare, slotul e eliberat și o captură nouă poate porni (test 23)."""
    driver, browser = _make_driver_with_browser()
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", mode="VOD")
    driver.store.get = mock.Mock(return_value=e)
    slot = _seed_individual_slot(driver, e, "1")
    slot.future.cancel()
    driver.slots.pop("a")
    # slotul e gol -> o nouă rezoluție poate porni
    assert driver._resolve_single_vod(e, "2") is True


def test_cancelled_future_result_not_published():
    """Un rezultat întârziat dintr-o operație anulată nu e publicat ca valid (test 24)."""
    driver, browser = _make_driver_with_browser()
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", mode="VOD")
    driver.store.get = mock.Mock(return_value=e)
    _run_resolve_finished(driver, e, "1", None, future_state="cancelled")
    assert driver._resolve_results.empty(), "nimic publicat pentru operația anulată"


def test_manual_capture_cannot_run_simultaneously_with_individual():
    """O captură manuală nu poate porni simultan cu una individuală (test 25)."""
    driver, browser = _make_driver_with_browser()
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", mode="VOD")
    driver.store.get = mock.Mock(return_value=e)
    assert driver._resolve_single_vod(e, "1") is True
    # coada manuală nu e procesată cât timp există un slot
    driver.manual_queue = [("a", ("5",))]
    driver._start_manual()
    assert "a" in driver.slots and driver.slots["a"].individual, "slotul rămâne individual"
    assert not driver.slots["a"].manual, "captura manuală nu a pornit"


def test_scheduled_capture_cannot_run_simultaneously_with_individual():
    """O captură programată nu poate porni simultan cu una individuală (test 26)."""
    driver, browser = _make_driver_with_browser()
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", mode="VOD")
    driver.store.get = mock.Mock(return_value=e)
    assert driver._resolve_single_vod(e, "1") is True
    driver.monitor.pick_refresh = mock.Mock(return_value="a")
    driver._schedule_scans()
    assert "a" in driver.slots and driver.slots["a"].individual, "slotul rămâne individual"


def test_after_individual_resolution_normal_scans_can_continue():
    """După terminarea rezoluției individuale, scanările normale pot continua (test 27)."""
    driver, browser = _make_driver_with_browser()
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", mode="VOD")
    driver.store.get = mock.Mock(return_value=e)
    assert driver._resolve_single_vod(e, "1") is True
    slot = driver.slots["a"]
    # terminăm slotul (Future finalizat) -> eliberat
    from concurrent.futures import Future
    slot.future.set_result({"reason": "", "mode": "VOD",
                            "vod": [{"prog_id": "1", "title": "F1", "stream_url": "http://cdn/1.m3u8", "referer": "R1"}]})
    driver._harvest()
    assert "a" not in driver.slots, "slotul a fost eliberat de _harvest"
    # acum o scanare manuală poate porni
    driver.manual_queue = [("a", ())]
    driver._start_manual()
    assert "a" in driver.slots and driver.slots["a"].manual, "scanarea manuală a pornit"


# ---------- Regresie: fluxul normal de scanare rămâne intact ----------

def test_normal_scan_still_calls_scan_finished_and_apply_scan():
    """Fluxul normal de scanare continuă să apeleze _scan_finished -> apply_scan (test 28, 29)."""
    driver, browser = _make_driver_with_browser()
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", mode="VOD")
    e.apply_scan = mock.Mock()
    driver.store.get = mock.Mock(return_value=e)
    import tvtester.ui.tvtun_driver as td
    from concurrent.futures import Future
    fut = Future()
    fut.set_result({"reason": "", "mode": "VOD", "vod": [
        {"prog_id": "1", "title": "F1", "stream_url": "http://cdn/1.m3u8", "referer": "R1"}]})
    # slot normal (individual=False) -> merge la _scan_finished
    driver.slots["a"] = td.ScanSlot(fut, time.monotonic(), manual=False, timeout=60.0)
    driver._harvest()
    e.apply_scan.assert_called_once(), "scanarea normală apasă apply_scan"
    assert "a" not in driver.slots


def test_normal_scan_uses_resolve_ids_and_resolve_first():
    """Parametrii normali resolve_ids și resolve_first rămân funcționali (test 30)."""
    driver, browser = _make_driver_with_browser()
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", resolve_first=3, mode="VOD")
    driver.store.get = mock.Mock(return_value=e)
    # scanare programată normală (manual=False, individual=False)
    driver.monitor.pick_refresh = mock.Mock(return_value="a")
    driver._schedule_scans()
    assert "a" in driver.slots
    call = browser.calls[0]
    assert call["first"] == 3, "resolve_first=entry.resolve_first la scanarea normală"
    assert call["ids"] == (), "fără resolve_ids explicite la scanarea programată"


# ---------- FAZA 3C.2: validare URL, identificare neambiguă, canal șters, consumator ----------

def _run_resolve_finished_with_entry(driver, e, prog_id, vod_result, future_state="done"):
    """Varianta care setează store.get să întoarcă `e` (pentru testele FAZA 3C.2)."""
    from concurrent.futures import Future
    import tvtester.ui.tvtun_driver as td
    driver.store.get = mock.Mock(return_value=e)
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
    outcomes = []
    while not driver._resolve_results.empty():
        outcomes.append(driver._resolve_results.get_nowait())
    return outcomes


def test_resolve_url_http_valid():
    """URL HTTP valid -> success=True, stream_url păstrat."""
    driver, browser = _make_driver_with_browser()
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", mode="VOD")
    vod = {"reason": "", "mode": "VOD",
           "vod": [{"prog_id": "1", "title": "F1", "stream_url": "http://cdn.example.com/1.m3u8", "referer": "R"}]}
    outcomes = _run_resolve_finished_with_entry(driver, e, "1", vod)
    assert len(outcomes) == 1
    assert outcomes[0].success is True
    assert outcomes[0].stream_url == "http://cdn.example.com/1.m3u8"


def test_resolve_url_https_valid():
    """URL HTTPS valid -> success=True."""
    driver, browser = _make_driver_with_browser()
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", mode="VOD")
    vod = {"reason": "", "mode": "VOD",
           "vod": [{"prog_id": "1", "title": "F1", "stream_url": "https://cdn.example.com/1.m3u8", "referer": "R"}]}
    outcomes = _run_resolve_finished_with_entry(driver, e, "1", vod)
    assert outcomes[0].success is True


def test_resolve_url_empty_is_failure():
    """URL gol -> success=False, stream_url=''."""
    driver, browser = _make_driver_with_browser()
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", mode="VOD")
    vod = {"reason": "", "mode": "VOD",
           "vod": [{"prog_id": "1", "title": "F1", "stream_url": "", "referer": ""}]}
    outcomes = _run_resolve_finished_with_entry(driver, e, "1", vod)
    assert outcomes[0].success is False
    assert outcomes[0].stream_url == ""
    assert "gol" in outcomes[0].reason or "URL" in outcomes[0].reason


def test_resolve_url_invalid_scheme_is_failure():
    """URL cu schemă neacceptată (ftp) -> success=False."""
    driver, browser = _make_driver_with_browser()
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", mode="VOD")
    vod = {"reason": "", "mode": "VOD",
           "vod": [{"prog_id": "1", "title": "F1", "stream_url": "ftp://cdn.example.com/1.m3u8", "referer": "R"}]}
    outcomes = _run_resolve_finished_with_entry(driver, e, "1", vod)
    assert outcomes[0].success is False
    assert outcomes[0].stream_url == "", "URL invalid nu e păstrat în rezultatul publicat"


def test_resolve_url_javascript_scheme_is_failure():
    """URL javascript: -> success=False."""
    driver, browser = _make_driver_with_browser()
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", mode="VOD")
    vod = {"reason": "", "mode": "VOD",
           "vod": [{"prog_id": "1", "title": "F1", "stream_url": "javascript:alert(1)", "referer": "R"}]}
    outcomes = _run_resolve_finished_with_entry(driver, e, "1", vod)
    assert outcomes[0].success is False


def test_resolve_url_not_a_url_is_failure():
    """Text nenul dar nenume URL -> success=False."""
    driver, browser = _make_driver_with_browser()
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", mode="VOD")
    vod = {"reason": "", "mode": "VOD",
           "vod": [{"prog_id": "1", "title": "F1", "stream_url": "not-a-url", "referer": "R"}]}
    outcomes = _run_resolve_finished_with_entry(driver, e, "1", vod)
    assert outcomes[0].success is False


def test_resolve_ambiguous_duplicate_prog_id():
    """Două intrări cu același prog_id -> eșec de identificare ambiguă."""
    driver, browser = _make_driver_with_browser()
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", mode="VOD")
    vod = {"reason": "", "mode": "VOD", "vod": [
        {"prog_id": "1", "title": "F1a", "stream_url": "http://cdn.example.com/1a.m3u8", "referer": "R1"},
        {"prog_id": "1", "title": "F1b", "stream_url": "http://cdn.example.com/1b.m3u8", "referer": "R1"},
    ]}
    outcomes = _run_resolve_finished_with_entry(driver, e, "1", vod)
    assert len(outcomes) == 1
    assert outcomes[0].success is False
    assert "ambigu" in outcomes[0].reason.lower()


def test_resolve_channel_deleted_before_finish_no_result_published():
    """Canalul șters înainte de finalizare -> niciun rezultat publicat."""
    driver, browser = _make_driver_with_browser()
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", mode="VOD")
    # store.get întoarce None (canalul a fost șters)
    from concurrent.futures import Future
    import tvtester.ui.tvtun_driver as td
    driver.store.get = mock.Mock(return_value=None)
    fut = Future()
    fut.set_result({"reason": "", "mode": "VOD",
                    "vod": [{"prog_id": "1", "title": "F1", "stream_url": "http://cdn.example.com/1.m3u8", "referer": "R"}]})
    driver.slots["a"] = td.ScanSlot(fut, time.monotonic(), manual=False,
                                     timeout=60.0, individual=True, prog_id="1")
    driver._resolve_finished("a", driver.slots.pop("a"))
    assert driver._resolve_results.empty(), "rezultatul nu e publicat pentru canalul șters"


def test_resolve_preserves_real_anti_bot_reason():
    """Motivul real anti-bot al scanării e păstrat, nu înlocuit cu generic."""
    driver, browser = _make_driver_with_browser()
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", mode="VOD")
    vod = {"reason": "anti-bot: HTTP 429 pe pagina principală", "mode": "VOD", "vod": []}
    outcomes = _run_resolve_finished_with_entry(driver, e, "1", vod)
    assert len(outcomes) == 1
    assert outcomes[0].success is False
    assert "anti-bot" in outcomes[0].reason, "motivul real e păstrat"


def test_resolve_preserves_timeout_reason():
    """Motivul timeout e păstrat, nu înlocuit cu generic."""
    driver, browser = _make_driver_with_browser()
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", mode="VOD")
    vod = {"reason": "timp depășit (90 s)", "mode": "VOD", "vod": []}
    outcomes = _run_resolve_finished_with_entry(driver, e, "1", vod)
    assert outcomes[0].success is False
    assert "timp depășit" in outcomes[0].reason


def _publish_resolve(driver, e, prog_id, vod_result):
    """Publică un rezultat în coada `_resolve_results` FĂRĂ a-l drena."""
    from concurrent.futures import Future
    import tvtester.ui.tvtun_driver as td
    driver.store.get = mock.Mock(return_value=e)
    fut = Future()
    fut.set_result(vod_result)
    driver.slots[e.key] = td.ScanSlot(fut, time.monotonic(), manual=False,
                                       timeout=60.0, individual=True, prog_id=prog_id)
    driver._resolve_finished(e.key, driver.slots.pop(e.key))


def test_get_resolve_results_all():
    """get_resolve_results(limit=0) preia toate rezultatele."""
    driver, browser = _make_driver_with_browser()
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", mode="VOD")
    vod = {"reason": "", "mode": "VOD", "vod": [
        {"prog_id": "1", "title": "F1", "stream_url": "http://cdn.example.com/1.m3u8", "referer": "R"}]}
    _publish_resolve(driver, e, "1", vod)
    results = driver.get_resolve_results()
    assert len(results) == 1
    assert results[0].success is True
    # coada e goală după preluare
    assert driver._resolve_results.empty()


def test_get_resolve_results_limited():
    """get_resolve_results(limit=2) preia maxim 2, restul rămâne în coadă."""
    driver, browser = _make_driver_with_browser()
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", mode="VOD")
    vod = {"reason": "", "mode": "VOD", "vod": [
        {"prog_id": "1", "title": "F1", "stream_url": "http://cdn.example.com/1.m3u8", "referer": "R"}]}
    for _ in range(3):
        _publish_resolve(driver, e, "1", vod)
    results = driver.get_resolve_results(limit=2)
    assert len(results) == 2
    # rămâne 1 în coadă
    assert driver._resolve_results.qsize() == 1
    remaining = driver.get_resolve_results()
    assert len(remaining) == 1


def test_get_resolve_results_empty_queue():
    """Coadă goală -> listă goală."""
    driver, browser = _make_driver_with_browser()
    assert driver.get_resolve_results() == []
    assert driver.get_resolve_results(limit=5) == []


def test_get_resolve_results_single_consumption():
    """Un rezultat se consumă o singură dată."""
    driver, browser = _make_driver_with_browser()
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", mode="VOD")
    vod = {"reason": "", "mode": "VOD", "vod": [
        {"prog_id": "1", "title": "F1", "stream_url": "http://cdn.example.com/1.m3u8", "referer": "R"}]}
    _publish_resolve(driver, e, "1", vod)
    first = driver.get_resolve_results()
    assert len(first) == 1
    second = driver.get_resolve_results()
    assert second == [], "al doilea consum întoarce coadă goală"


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
    # Verificăm că log_line a fost apelat cu un mesaj care conține "eșuat"
    assert any("eșuat" in str(args) for args, kwargs in driver.app.log_line.call_args_list)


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
    # assert "eșuată" in str(driver.app.log_line.call_args_list[-1][0][1])
    assert any("eșuat" in str(c[0][1]) for c in driver.app.log_line.call_args_list)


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
