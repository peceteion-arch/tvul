"""TvTunDriver: ciclul de viață al executorului, concurența și reparațiile din revizuirea tabului TvTun.

Toate testele sunt DETERMINISTE: se sincronizează cu `Event` / `Barrier` / `Condition` (cu timeout doar ca
plasă de siguranță, nu ca metodă de sincronizare). Niciun `time.sleep()`.

Driverul e cel real (`TvTunDriver.__init__`, `Monitor` real, store real pe disc temporar); doar Chrome
(Future-uri false), rețeaua (`check_stream`) și ceasul sunt înlocuite.
"""

from __future__ import annotations

import inspect
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from unittest import mock

import pytest

from tvtester.catalog.entries import ST_ERROR, ST_OK
from tvtester.catalog.monitor import _iso, seconds_until
from tvtester.catalog.quiet import QuietHours
from tvtester.catalog.tvtun_store import MODE_LIVE, MODE_VOD, TvTunItem, TvTunStore
from tvtester.models import Kind
from tvtester.recheck import CheckResult
from tvtester.settings import Settings
from tvtester.ui import tvtun_driver as td

WAIT = 10.0   # plafon de siguranță pentru așteptări; un test corect nu îl atinge niciodată

LIVE_RESULT = {
    "reason": "", "channel_name": "Digi", "mode": "LIVE", "now_title": "", "now_time": "",
    "live_url": "http://cdn/new.m3u8", "live_referer": "https://tvtun.com/", "vod": [],
}


class Clock:
    def __init__(self) -> None:
        self.now = time.time()

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class StubApp:
    """Doar ce folosește driverul din aplicație."""

    def __init__(self, tmp_path) -> None:
        self.settings = Settings()
        self.settings.recheck_workers = 2
        self.settings.recheck_timeout_s = 5.0
        self.settings.monitor_gap_min_s = self.settings.monitor_gap_max_s = 3
        self.settings.tvtun_monitor_enabled = True
        self.browser_state = "ready"
        self.log_line = mock.Mock()
        self.root = mock.Mock()
        self.tvtun = TvTunStore(tmp_path / "tvtun.json")
        self.scans: list[Future] = []
        self.browser = mock.Mock()
        self.browser.scan_tvtun_tab = self._scan

    def _scan(self, url, timeout, resolve_ids=(), resolve_first=0) -> Future:
        future: Future = Future()
        self.scans.append(future)
        return future

    def safe(self, action, *args):
        return action(*args)

    def quiet_hours(self) -> QuietHours:
        return QuietHours()


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def driver(tmp_path, clock):
    app = StubApp(tmp_path)
    tab = mock.Mock()
    tab.app = app
    drv = td.TvTunDriver(tab)          # __init__ real: prinde și atribute uitate
    drv.monitor.clock = clock
    yield drv
    drv.stop()


@pytest.fixture
def instant_checks(monkeypatch):
    """check_stream instantaneu, cu evidența apelurilor."""
    calls: list[str] = []

    def fake(url, referer, timeout):
        calls.append(url)
        return CheckResult(ST_OK, "ok", 1)

    monkeypatch.setattr(td, "check_stream", fake)
    return calls


class GatedCheck:
    """check_stream care rămâne blocat până e eliberat: verificarea e «în curs» cât vrem noi."""

    def __init__(self, monkeypatch) -> None:
        self.started = threading.Event()
        self.release = threading.Event()
        monkeypatch.setattr(td, "check_stream", self)

    def __call__(self, url, referer, timeout) -> CheckResult:
        self.started.set()
        self.release.wait(WAIT)
        return CheckResult(ST_OK, "ok", 1)


def live_entry(driver, clock, key_url="https://tvtun.com/canal/?url=digi"):
    entry = driver.store.add(key_url)
    entry.mode = MODE_LIVE
    entry.live_url = "http://old/live.m3u8"
    entry.live_referer = "https://tvtun.com/"
    entry.next_check = _iso(clock.now - 10)     # datorat acum
    return entry


def vod_entry(driver, clock):
    entry = driver.store.add("https://tvtun.com/canal/?url=filme")
    entry.mode = MODE_VOD
    item = TvTunItem(prog_id="1", title="Film", stream_url="http://cdn/1.m3u8", referer="R")
    item.next_check = _iso(clock.now - 10)
    entry.items = [item]
    return entry, item


def errors_logged(driver) -> list:
    return [c for c in driver.app.log_line.call_args_list if c.args and c.args[0] == Kind.ERROR]


# ============================================================
# Executor: deadlock, o singură definiție, lock non-reentrant
# ============================================================

def test_single_definition_and_single_submit_site():
    source = inspect.getsource(td)
    assert source.count("def _get_shared_executor(") == 1
    assert source.count("def _get_shared_executor_locked(") == 1
    # niciun submit direct în afara mecanismului comun (LIVE, VOD periodic, VOD rezolvat)
    assert source.count(".submit(") == 1, "executor.submit() trebuie să existe doar în _submit_shared_check"


def test_executor_lock_is_not_reentrant_and_locked_variant_does_not_retake_it(driver):
    lock = driver._executor_lock
    with lock:
        assert not lock.acquire(blocking=False), "lock-ul NU trebuie să fie RLock"
        # varianta _locked presupune lock-ul deținut: nu-l reia, deci nu se blochează
        executor = driver._get_shared_executor_locked()
    assert isinstance(executor, ThreadPoolExecutor)


def test_submit_shared_check_does_not_deadlock_and_task_reaches_worker(driver):
    ran = threading.Event()
    seen: list[threading.Thread] = []
    outcome: dict[str, bool] = {}

    def task() -> None:
        seen.append(threading.current_thread())
        ran.set()

    def call() -> None:
        outcome["accepted"] = driver._submit_shared_check("x", task)

    caller = threading.Thread(target=call, daemon=True)
    caller.start()
    caller.join(WAIT)
    assert not caller.is_alive(), "DEADLOCK: _submit_shared_check nu se mai termină"
    assert outcome["accepted"] is True
    assert ran.wait(WAIT)
    assert seen[0] is not threading.main_thread()
    assert seen[0].name.startswith("tvtun-check")


def test_lazy_creation_race_yields_one_instance(driver):
    n = 12
    barrier = threading.Barrier(n, timeout=WAIT)
    got: list[ThreadPoolExecutor] = []
    guard = threading.Lock()

    def grab() -> None:
        barrier.wait()
        executor = driver._get_shared_executor()
        with guard:
            got.append(executor)

    threads = [threading.Thread(target=grab, daemon=True) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(WAIT)
    assert len(got) == n
    assert len({id(e) for e in got}) == 1


# ============================================================
# Lifecycle: stop / submit / restart
# ============================================================

def test_submit_after_stop_is_rejected_without_recreating_executor(driver):
    assert driver._submit_shared_check("a", lambda: None)
    assert driver._shared_executor is not None
    driver.stop()
    assert driver._shared_executor is None

    ran: list[int] = []
    assert driver._submit_shared_check("b", ran.append, 1) is False
    assert driver._shared_executor is None, "executorul nu are voie să fie recreat după stop()"
    assert ran == []


def test_restart_same_driver_object_gets_a_fresh_executor(driver):
    assert driver._submit_shared_check("a", lambda: None)
    first = driver._shared_executor
    driver.stop()
    with pytest.raises(RuntimeError):
        first.submit(lambda: None)          # cel vechi e închis de-adevăratelea

    driver.start()                          # ACELAȘI obiect TvTunDriver
    ran = threading.Event()
    assert driver._submit_shared_check("c", ran.set) is True
    assert ran.wait(WAIT)
    assert driver._shared_executor is not first


def test_concurrent_submit_and_stop_never_deadlock_nor_raise_nor_strand_ids(driver):
    submitters, per_thread = 6, 150
    barrier = threading.Barrier(submitters + 1, timeout=WAIT)
    cond = threading.Condition()
    errors: list[BaseException] = []

    def finish(task_id: str) -> None:
        driver.checking.discard(task_id)
        with cond:
            cond.notify_all()

    def hammer(index: int) -> None:
        try:
            barrier.wait()
            for i in range(per_thread):
                task_id = f"{index}:{i}"
                driver.checking.add(task_id)
                if not driver._submit_shared_check(task_id, finish, task_id):
                    driver.checking.discard(task_id)      # respins: exact ce face codul real
        except BaseException as exc:  # noqa: BLE001 - tocmai asta verificăm: nicio excepție scăpată
            errors.append(exc)

    threads = [threading.Thread(target=hammer, args=(i,), daemon=True) for i in range(submitters)]
    for t in threads:
        t.start()
    barrier.wait()
    driver.stop()                                         # concurent cu submit-urile
    for t in threads:
        t.join(WAIT)

    assert not any(t.is_alive() for t in threads), "blocaj între submit și stop"
    assert errors == []
    assert driver._shared_executor is None, "executor recreat după stop()"
    with cond:   # cele pornite se termină singure; cele anulate au fost eliberate de callback
        assert cond.wait_for(lambda: not driver.checking, timeout=WAIT), f"id-uri blocate: {sorted(driver.checking)[:5]}"


def test_stop_cancels_queued_checks_and_releases_their_ids(driver):
    driver.app.settings.recheck_workers = 1
    started, gate = threading.Event(), threading.Event()
    ran: list[int] = []

    def blocker() -> None:
        started.set()
        gate.wait(WAIT)

    driver.checking.update({"run", "q1", "q2", "q3"})
    assert driver._submit_shared_check("run", blocker)
    assert started.wait(WAIT)
    for i in (1, 2, 3):
        assert driver._submit_shared_check(f"q{i}", ran.append, i)

    executor = driver._shared_executor
    driver.stop()
    # coada anulată: id-urile ei sunt libere; doar cel deja pornit rămâne (se eliberează singur)
    assert driver.checking == {"run"}

    gate.set()
    for worker in list(executor._threads):      # thread-ul worker se termină după blocker
        worker.join(WAIT)
        assert not worker.is_alive()
    assert ran == [], "task-urile din coadă n-au voie să ruleze după stop()"


# ============================================================
# Submit respins / eșuat și excepții de worker
# ============================================================

def test_submit_failure_releases_only_that_id_and_does_not_break_the_batch(driver, instant_checks):
    real = driver._get_shared_executor()
    calls = {"n": 0}

    class FlakyExecutor:
        def submit(self, fn, *args):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("can't start new thread")
            return real.submit(fn, *args)

        def shutdown(self, *a, **k):
            real.shutdown(*a, **k)

    driver._shared_executor = FlakyExecutor()
    first = live_entry(driver, Clock(), "https://tvtun.com/canal/?url=a")
    second = live_entry(driver, Clock(), "https://tvtun.com/canal/?url=b")

    driver._spawn_checks([first, second])            # nu aruncă

    assert first.key not in driver.checking          # respins: id eliberat
    assert driver._results.get(timeout=WAIT)[0] == second.key   # al doilea a pornit normal
    assert any(c.args[0] == Kind.WARNING for c in driver.app.log_line.call_args_list)
    assert driver._results.empty(), "nu se publică rezultat pentru o verificare care n-a pornit"


def test_worker_exception_gives_st_error_releases_id_and_reuses_executor(driver, monkeypatch):
    driver.app.settings.recheck_workers = 1          # FIFO: santinela rulează după task-ul defect

    def boom(url, referer, timeout):
        raise OSError("rețea căzută")

    monkeypatch.setattr(td, "check_stream", boom)
    entry = live_entry(driver, Clock())
    driver._spawn_checks([entry])
    key, prog_id, result = driver._results.get(timeout=WAIT)
    assert (key, prog_id, result.status) == (entry.key, None, ST_ERROR)

    executor = driver._shared_executor
    done = threading.Event()
    assert driver._submit_shared_check("sentinel", done.set)
    assert done.wait(WAIT)                           # task-ul defect s-a încheiat complet înaintea santinelei
    assert entry.key not in driver.checking
    assert driver._shared_executor is executor, "executorul se reutilizează după o excepție de worker"


def test_all_flows_use_the_shared_mechanism_and_one_global_limit(driver, clock, instant_checks):
    driver.app.settings.recheck_workers = 1
    spy = mock.Mock(wraps=driver._submit_shared_check)
    driver._submit_shared_check = spy

    live = live_entry(driver, clock)
    vod, item = vod_entry(driver, clock)
    driver._spawn_checks([live])                                                     # LIVE
    driver._spawn_vod_checks([(vod.key, item)])                                      # VOD periodic
    driver._spawn_vod_check_from_resolve(td.VodResolveResult(                        # VOD rezolvat
        entry_key=vod.key, prog_id=item.prog_id, stream_url=item.stream_url, referer="R", success=True))
    driver._spawn_check(live)                                                        # LIVE după scanare

    submitted = {c.args[0] for c in spy.call_args_list}
    assert live.key in submitted
    assert f"{vod.key}:{item.prog_id}" in submitted
    assert f"vod-resolve:{vod.key}:{item.prog_id}" in submitted
    assert driver._shared_executor._max_workers == 1, "limita globală recheck_workers"


# ============================================================
# Reparațiile din revizuire (cele 4 bug-uri reproduse)
# ============================================================

def test_post_scan_live_check_is_tracked_and_does_not_allow_a_second_capture(driver, clock, monkeypatch):
    gate = GatedCheck(monkeypatch)
    entry = live_entry(driver, clock)
    entry.refresh_due = _iso(clock.now - 1)           # avarie: prima captură e datorată

    driver._schedule_scans()
    assert len(driver.app.scans) == 1 and entry.key in driver.monitor.inflight
    driver.app.scans[0].set_result(dict(LIVE_RESULT))
    driver._harvest()                                 # _scan_finished -> verificarea HTTP pornește în fundal
    assert gate.started.wait(WAIT)
    assert entry.key in driver.checking, "verificarea de după scanare trebuie să fie înregistrată"

    clock.advance(120)                                # a trecut și pauza minimă dintre capturi
    driver._schedule_checks()
    driver._schedule_scans()
    assert len(driver.app.scans) == 1, "NU se pornește a doua captură cât verificarea e în curs"

    gate.release.set()
    key, prog_id, result = driver._results.get(timeout=WAIT)
    driver._check_finished(key, prog_id, result)      # ce face următorul tick
    assert entry.status == ST_OK and entry.attempts == 0
    assert entry.key not in driver.checking


def test_second_check_not_started_for_a_result_that_is_already_queued(driver, clock, instant_checks):
    """Fereastra cursei: workerul a pus rezultatul și a scos id-ul, UI-ul încă nu l-a aplicat."""
    entry = live_entry(driver, clock)
    driver._results.put((entry.key, None, CheckResult(ST_OK, "ok", 1)))

    driver._schedule_checks()

    assert driver.checking == set(), "canalul n-are voie să fie re-verificat"
    assert instant_checks == []
    assert seconds_until(entry.next_check, clock.now) > 0, "rezultatul a fost aplicat și canalul reprogramat"


def test_second_vod_check_not_started_for_a_queued_vod_result(driver, clock, instant_checks):
    entry, item = vod_entry(driver, clock)
    driver._results.put((entry.key, item.prog_id, CheckResult(ST_OK, "ok", 1)))

    driver._schedule_checks()

    assert driver.checking == set()
    assert instant_checks == []
    assert seconds_until(item.next_check, clock.now) > 0


def test_drain_survives_a_bad_result_and_releases_its_id(driver, clock, monkeypatch):
    entry, item = vod_entry(driver, clock)
    other = live_entry(driver, clock, "https://tvtun.com/canal/?url=alt")
    driver.checking.update({f"{entry.key}:{item.prog_id}", other.key})
    driver._results.put((entry.key, item.prog_id, CheckResult(ST_OK, "ok", 1)))
    driver._results.put((other.key, None, CheckResult(ST_OK, "ok", 1)))

    real = driver._check_finished

    def flaky(key, prog_id, result):
        if prog_id is not None:
            raise ValueError("rezultat defect")
        return real(key, prog_id, result)

    monkeypatch.setattr(driver, "_check_finished", flaky)
    driver._drain_checks()

    assert driver.checking == set(), "niciun id nu rămâne blocat"
    assert driver._results.empty()
    assert other.status == ST_OK, "rezultatul următor s-a procesat normal"
    assert len(errors_logged(driver)) == 1


def test_unprocessable_scan_does_not_leave_the_capture_inflight_forever(driver, clock, monkeypatch):
    entry = live_entry(driver, clock)
    entry.refresh_due = _iso(clock.now - 1)
    driver._schedule_scans()
    assert entry.key in driver.monitor.inflight

    def boom(key, slot):
        raise RuntimeError("boom")

    monkeypatch.setattr(driver, "_scan_finished", boom)
    driver.app.scans[0].set_result(dict(LIVE_RESULT))
    driver._harvest()

    assert entry.key not in driver.monitor.inflight
    assert len(errors_logged(driver)) == 1
    clock.advance(120)
    entry.refresh_due = _iso(clock.now - 1)
    driver._schedule_scans()
    assert len(driver.app.scans) == 2, "capturile automate nu rămân blocate"
