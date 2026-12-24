"""Teste deterministe pentru coalescing-ul din CentralSyncService.

Sincronizarea se face cu Event / Barrier / lock cu puncte de oprire; `sleep()` nu e folosit ca
mecanism de sincronizare. Adaptoarele, magazinele și `build_payload()` sunt cele reale; singura
operație înlocuită este trimiterea HTTP (`client.send_sync_payload`), care e și punctul în care
un test poate «ține» o execuție deschisă.
"""

from __future__ import annotations

import copy
import os
import tempfile
import threading
import unittest
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

os.environ.setdefault("TVTESTER_HOME", tempfile.mkdtemp(prefix="tvtester-test-"))

from central_sync.integration.service import CentralSyncService  # noqa: E402
from tvtester.catalog.entries import CatalogEntry  # noqa: E402
from tvtester.catalog.store import Catalog, StreamStore  # noqa: E402
from tvtester.catalog.tvtun_store import MODE_LIVE, TvTunStore  # noqa: E402
from tvtester.settings import Settings  # noqa: E402

WAIT = 10.0  # plafon de siguranță; un test corect nu îl atinge
CANALE = "canale_tv_net"
TVTUN = "tvtun"


class Gate:
    """Punct de oprire: `reached` = threadul a ajuns aici; `proceed` = testul îl eliberează."""

    def __init__(self) -> None:
        self.reached = threading.Event()
        self.proceed = threading.Event()

    def wait_reached(self) -> None:
        assert self.reached.wait(WAIT), "punctul de oprire nu a fost atins"

    def release(self) -> None:
        self.proceed.set()


class FakeApp:
    """Doar ce cere CentralSyncService: magazine REALE, pe disc temporar (nu se apelează load())."""

    def __init__(self, folder: Path) -> None:
        self.catalog = Catalog(folder / "channels.json", default_path=folder / "none.json")
        self.streams = StreamStore(folder / "streams.json", seed_path=folder / "none.json")
        self.tvtun = TvTunStore(folder / "tvtun.json")
        self.settings = Settings()

    def add_canale_channel(self, key: str, stream_url: str) -> None:
        self.catalog.entries.append(CatalogEntry(
            key=key, source_label=key.upper(), label=key.upper(),
            embed_url=f"https://canale-tv.net/{key}",
        ))
        self.streams.set_found(key, stream_url, "https://canale-tv.net/")

    def add_tvtun_live(self, slug: str, live_url: str) -> None:
        entry = self.tvtun.add(f"https://tvtun.com/canal/?url={slug}", name=slug.upper())
        entry.mode = MODE_LIVE
        entry.live_url = live_url


class Probe:
    """Observă apelurile REALE `build_payload()` și `send_sync_payload()`.

    «În zbor» = intervalul dintre începutul `build_payload()` și sfârșitul `send_sync_payload()`
    al aceleiași execuții; două execuții simultane ale aceleiași surse ar da max_in_flight == 2.
    """

    def __init__(self, service: CentralSyncService) -> None:
        self.cv = threading.Condition()
        self.builds: dict[str, list[dict]] = defaultdict(list)
        self.build_args: dict[str, list[tuple]] = defaultdict(list)
        self.build_threads: dict[str, list[int]] = defaultdict(list)
        self.sent: dict[str, list[dict]] = defaultdict(list)
        self.completed: dict[str, int] = defaultdict(int)
        self.in_flight: dict[str, int] = defaultdict(int)
        self.max_in_flight: dict[str, int] = defaultdict(int)
        self.errors: list[str] = []
        self._gates: dict[tuple[str, int], Gate] = {}

        for adapter in service._registry.list_adapters():
            adapter.build_payload = self._wrap_build(adapter.source_key, adapter.build_payload)
        service._client.send_sync_payload = self._send

    def gate_send(self, key: str, n: int) -> Gate:
        """Oprește a n-a trimitere (0-based) a sursei `key`, DUPĂ ce payload-ul a fost construit."""
        gate = Gate()
        self._gates[(key, n)] = gate
        return gate

    def _wrap_build(self, key, real):
        def build(started_at, finished_at, scan_id=None):
            with self.cv:
                self.in_flight[key] += 1
                self.max_in_flight[key] = max(self.max_in_flight[key], self.in_flight[key])
                self.build_threads[key].append(threading.get_ident())
                self.build_args[key].append((started_at, finished_at))
            try:
                payload = real(started_at, finished_at, scan_id)
            except Exception as exc:  # noqa: BLE001
                with self.cv:
                    self.in_flight[key] -= 1
                    self.errors.append(f"build {key}: {exc!r}")
                raise
            with self.cv:
                self.builds[key].append(copy.deepcopy(payload))
            return payload
        return build

    def _send(self, payload):
        key = payload["source"]["key"]
        with self.cv:
            n = len(self.sent[key])
            self.sent[key].append(copy.deepcopy(payload))
            self.cv.notify_all()
        gate = self._gates.get((key, n))
        if gate is not None:
            gate.reached.set()
            if not gate.proceed.wait(WAIT):
                self.errors.append(f"gate {key}#{n} neeliberat")
        with self.cv:
            self.in_flight[key] -= 1
            self.completed[key] += 1
            self.cv.notify_all()
        return {}

    def wait_sent(self, key: str, count: int) -> None:
        with self.cv:
            assert self.cv.wait_for(lambda: len(self.sent[key]) >= count, WAIT), \
                f"{key}: nu s-au trimis {count} payload-uri"

    def wait_completed(self, key: str, count: int) -> None:
        with self.cv:
            assert self.cv.wait_for(lambda: self.completed[key] >= count, WAIT), \
                f"{key}: nu s-au finalizat {count} execuții"

    def release_all(self) -> None:
        for gate in self._gates.values():
            gate.release()


class GatedLock:
    """Înlocuiește `service._lock`. Oprește PRIMUL thread `sync-*` care ia lock-ul înainte de
    a n-a sa achiziție, ca testul să decidă exact ordinea față de un `sync_source()` concurent."""

    def __init__(self) -> None:
        self._inner = threading.Lock()
        self._guard = threading.Lock()
        self._target: int | None = None
        self._count = 0
        self._gates: dict[int, Gate] = {}

    def gate_acquisition(self, ordinal: int) -> Gate:
        gate = Gate()
        self._gates[ordinal] = gate
        return gate

    def _before_acquire(self) -> None:
        current = threading.current_thread()
        if not current.name.startswith("sync-"):
            return
        with self._guard:
            if self._target is None:
                self._target = current.ident
            if current.ident != self._target:
                return
            self._count += 1
            gate = self._gates.get(self._count)
        if gate is not None:
            gate.reached.set()
            assert gate.proceed.wait(WAIT), "GatedLock neeliberat"

    def acquire(self, blocking=True, timeout=-1):
        self._before_acquire()
        return self._inner.acquire(blocking, timeout)

    def release(self) -> None:
        self._inner.release()

    def locked(self) -> bool:
        return self._inner.locked()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc) -> None:
        self.release()


class NonAtomicService(CentralSyncService):
    """Reproduce defectul din 3C.3: flagul e verificat într-o secțiune critică, iar slotul e
    eliberat într-o ALTA. Folosit doar ca să dovedim că harnessul prinde cursa."""

    def _worker_loop(self, source_key, start, end):
        try:
            while True:
                self._run_one_sync(source_key, start, end)
                with self._lock:                       # achiziția #1: verifică flagul
                    again = self._rerun_requested.get(source_key) and not self._closing
                    if again:
                        self._rerun_requested[source_key] = False
                if not again:
                    break
                start = end = None
        finally:
            with self._lock:                           # achiziția #2: eliberează slotul
                self._active_workers[source_key] = False
                self._active_threads.discard(threading.current_thread())


def join_workers(service: CentralSyncService) -> None:
    """Așteaptă (join cu timeout, nu sleep) toți workerii serviciului."""
    while True:
        with service._lock:
            threads = list(service._active_threads)
        if not threads:
            return
        for thread in threads:
            thread.join(WAIT)
            assert not thread.is_alive(), f"{thread.name} nu s-a terminat"


def join_source(service: CentralSyncService, key: str) -> None:
    """Așteaptă doar workerul sursei `key` (celelalte pot rămâne blocate)."""
    with service._lock:
        threads = [t for t in service._active_threads if t.name == f"sync-{key}"]
    for thread in threads:
        thread.join(WAIT)
        assert not thread.is_alive(), f"{thread.name} nu s-a terminat"


class ServiceTestCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.app = FakeApp(Path(tmp.name))
        self.app.add_canale_channel("ch1", "https://cdn.example/old.m3u8")
        self.app.add_tvtun_live("tv1", "https://cdn.example/tv1.m3u8")
        self._probes: list[Probe] = []
        self._services: list[CentralSyncService] = []
        self.addCleanup(self._shutdown)   # LIFO: rulează înaintea ștergerii directorului

    def make_service(self, cls=CentralSyncService):
        env = {CentralSyncService.ENV_API_URL: "https://api.example",
               CentralSyncService.ENV_BEARER_TOKEN: "token"}
        with mock.patch.dict(os.environ, env, clear=True):
            service = cls(self.app)
        # Testele de coalescing verifică corectitudinea cozii, nu limita de 60 s între sync-uri
        # (aceea are teste proprii în test_retry_and_triggers.py).
        service.MIN_SYNC_INTERVAL_S = 0.0
        probe = Probe(service)
        self._services.append(service)
        self._probes.append(probe)
        return service, probe

    def _shutdown(self) -> None:
        for probe in self._probes:
            probe.release_all()
        for service in self._services:
            service.mark_closing()
            join_workers(service)
        for probe in self._probes:
            self.assertEqual(probe.errors, [])


class TestCoalescing(ServiceTestCase):

    # 1
    def test_single_request_builds_exactly_one_payload(self):
        service, probe = self.make_service()
        service.sync_source(CANALE)
        join_workers(service)

        self.assertEqual(len(probe.builds[CANALE]), 1)
        self.assertEqual(len(probe.sent[CANALE]), 1)
        payload = probe.builds[CANALE][0]
        self.assertEqual(payload["source"]["key"], CANALE)
        self.assertEqual([c["source_channel_key"] for c in payload["channels"]], ["ch1"])
        self.assertEqual(payload["channels"][0]["streams"][0]["url"], "https://cdn.example/old.m3u8")
        self.assertFalse(service._active_workers[CANALE])
        self.assertFalse(service._rerun_requested[CANALE])
        self.assertEqual(service.drain_logs(), [("INFO", f"Sincronizare finalizată pentru {CANALE}.")])

    # 2
    def test_many_requests_during_run_cause_exactly_one_extra_resync(self):
        service, probe = self.make_service()
        gate = probe.gate_send(CANALE, 0)
        service.sync_source(CANALE)
        gate.wait_reached()

        for _ in range(3):
            service.sync_source(CANALE)
        self.assertTrue(service._rerun_requested[CANALE])
        self.assertEqual(len(service._active_threads), 1)

        gate.release()
        join_workers(service)

        self.assertEqual(len(probe.builds[CANALE]), 2)
        self.assertEqual(len(probe.sent[CANALE]), 2)
        self.assertEqual(len(set(probe.build_threads[CANALE])), 1, "ambele execuții în același worker")
        self.assertEqual(probe.max_in_flight[CANALE], 1)

    # 3
    def test_resync_payload_reflects_local_data_changed_after_first_run(self):
        service, probe = self.make_service()
        gate = probe.gate_send(CANALE, 0)
        first_start = datetime(2020, 1, 1, tzinfo=timezone.utc)
        first_end = datetime(2020, 1, 1, 0, 0, 5, tzinfo=timezone.utc)

        service.sync_source(CANALE, started_at=first_start, finished_at=first_end)
        gate.wait_reached()

        # Datele locale se schimbă DUPĂ ce primul payload a fost deja construit.
        self.app.streams.set_found("ch1", "https://cdn.example/new.m3u8", "https://canale-tv.net/")
        self.app.add_canale_channel("ch2", "https://cdn.example/ch2.m3u8")
        service.sync_source(CANALE)
        gate.release()
        join_workers(service)

        first, second = probe.builds[CANALE]
        self.assertEqual([c["source_channel_key"] for c in first["channels"]], ["ch1"])
        self.assertEqual(first["channels"][0]["streams"][0]["url"], "https://cdn.example/old.m3u8")
        self.assertEqual(first["started_at"], "2020-01-01T00:00:00Z")

        self.assertEqual([c["source_channel_key"] for c in second["channels"]], ["ch1", "ch2"])
        self.assertEqual(second["channels"][0]["streams"][0]["url"], "https://cdn.example/new.m3u8")
        self.assertNotEqual(second["started_at"], first["started_at"])
        self.assertEqual(probe.build_args[CANALE][0], (first_start, first_end))
        self.assertNotEqual(probe.build_args[CANALE][1][0], first_start)

    # 4a
    def test_request_between_flag_check_and_slot_release_is_not_lost(self):
        """Workerul a terminat de lucrat, dar încă nu a luat decizia. Cererea nouă trebuie executată."""
        service, probe = self.make_service()
        lock = GatedLock()
        service._lock = lock
        gate = lock.gate_acquisition(1)          # achiziția de decizie (verificare + eliberare)

        service.sync_source(CANALE)
        gate.wait_reached()
        service.sync_source(CANALE)              # sosește chiar înainte de decizie
        self.assertTrue(service._rerun_requested[CANALE])
        gate.release()
        join_workers(service)

        self.assertEqual(len(probe.builds[CANALE]), 2)
        self.assertEqual(probe.max_in_flight[CANALE], 1)

    # 4b
    def test_request_right_after_slot_release_starts_new_worker(self):
        """Slotul e deja liber, dar vechiul thread nu a ieșit încă. Cererea pornește un worker nou."""
        service, probe = self.make_service()
        lock = GatedLock()
        service._lock = lock
        gate = lock.gate_acquisition(2)          # `finally` — după eliberarea slotului

        service.sync_source(CANALE)
        gate.wait_reached()
        self.assertFalse(service._active_workers[CANALE])

        service.sync_source(CANALE)
        probe.wait_completed(CANALE, 2)          # al doilea worker termină cât timp primul e blocat
        gate.release()
        join_workers(service)

        self.assertEqual(len(probe.builds[CANALE]), 2)
        self.assertEqual(len(set(probe.build_threads[CANALE])), 2)
        self.assertEqual(probe.max_in_flight[CANALE], 1)
        self.assertFalse(service._active_workers[CANALE])

    # 4c
    def test_harness_reproduces_the_lost_request_race_on_non_atomic_release(self):
        """Dovada că tehnica de la 4a/4b prinde defectul 3C.3: cu verificare și eliberare în
        secțiuni critice separate, cererea din interstițiu se pierde."""
        service, probe = self.make_service(NonAtomicService)
        lock = GatedLock()
        service._lock = lock
        gate = lock.gate_acquisition(2)          # între verificarea flagului și eliberarea slotului

        service.sync_source(CANALE)
        gate.wait_reached()
        service.sync_source(CANALE)              # slotul e încă «ocupat» -> doar marchează flagul
        gate.release()
        join_workers(service)

        self.assertEqual(len(probe.builds[CANALE]), 1, "cererea s-a pierdut (comportament așteptat la varianta defectă)")
        self.assertTrue(service._rerun_requested[CANALE])

    # 5
    def test_no_simultaneous_executions_of_same_source(self):
        service, probe = self.make_service()
        gate = probe.gate_send(CANALE, 0)
        service.sync_source(CANALE)
        gate.wait_reached()

        barrier = threading.Barrier(5)

        def request():
            barrier.wait(WAIT)
            service.sync_source(CANALE)

        threads = [threading.Thread(target=request) for _ in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(WAIT)
            self.assertFalse(t.is_alive())

        # Cât timp prima execuție e deschisă, nicio a doua nu a început.
        self.assertEqual(len(probe.builds[CANALE]), 1)
        self.assertEqual(probe.in_flight[CANALE], 1)
        gate.release()
        join_workers(service)

        self.assertEqual(len(probe.builds[CANALE]), 2)
        self.assertEqual(probe.max_in_flight[CANALE], 1)
        self.assertEqual(len(set(probe.build_threads[CANALE])), 1)

    # 6
    def test_sources_run_independently(self):
        service, probe = self.make_service()
        canale_gate = probe.gate_send(CANALE, 0)
        service.sync_source(CANALE)
        canale_gate.wait_reached()

        service.sync_source(TVTUN)               # tvtun termină complet cât canale e blocată
        probe.wait_completed(TVTUN, 1)
        join_source(service, TVTUN)

        self.assertEqual(probe.completed[CANALE], 0)
        self.assertTrue(service._active_workers[CANALE])
        self.assertFalse(service._active_workers[TVTUN])
        tvtun_payload = probe.builds[TVTUN][0]
        self.assertEqual(tvtun_payload["source"]["key"], TVTUN)
        self.assertEqual([c["name"] for c in tvtun_payload["channels"]], ["TV1"])

        canale_gate.release()
        join_workers(service)
        self.assertEqual(len(probe.builds[CANALE]), 1)
        self.assertEqual(len(probe.builds[TVTUN]), 1)
        self.assertNotEqual(probe.build_threads[CANALE], probe.build_threads[TVTUN])

    # 7a
    def test_mark_closing_cancels_pending_resync(self):
        service, probe = self.make_service()
        gate = probe.gate_send(CANALE, 0)
        service.sync_source(CANALE)
        gate.wait_reached()
        service.sync_source(CANALE)
        self.assertTrue(service._rerun_requested[CANALE])

        service.mark_closing()
        self.assertFalse(any(service._rerun_requested.values()))

        gate.release()
        join_workers(service)
        self.assertEqual(len(probe.builds[CANALE]), 1)
        self.assertFalse(service._active_workers[CANALE])

    # 7b
    def test_mark_closing_before_worker_decision_prevents_resync(self):
        service, probe = self.make_service()
        lock = GatedLock()
        service._lock = lock
        gate = lock.gate_acquisition(1)

        service.sync_source(CANALE)
        gate.wait_reached()
        service.sync_source(CANALE)              # cerere acceptată (încă nu e închidere)
        service.mark_closing()                   # apoi închidere, înainte de decizia workerului
        gate.release()
        join_workers(service)

        self.assertEqual(len(probe.builds[CANALE]), 1)

    # 7c
    def test_no_new_sync_starts_after_closing(self):
        service, probe = self.make_service()
        service.mark_closing()
        service.sync_source(CANALE)
        service.sync_source(TVTUN)

        self.assertEqual(len(service._active_threads), 0)
        self.assertEqual(sum(len(v) for v in probe.builds.values()), 0)
        self.assertTrue(service.wait_for_workers_nonblocking())

    # extra: ciclul de viață
    def test_thread_start_failure_releases_slot(self):
        service, probe = self.make_service()
        with mock.patch.object(threading.Thread, "start", side_effect=RuntimeError("no threads")):
            service.sync_source(CANALE)

        self.assertFalse(service._active_workers[CANALE])
        self.assertEqual(len(service._active_threads), 0)
        logs = service.drain_logs()
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0][0], "ERROR")

        service.sync_source(CANALE)              # slotul nu a rămas blocat
        join_workers(service)
        self.assertEqual(len(probe.builds[CANALE]), 1)

    def test_worker_visible_to_nonblocking_wait_while_running(self):
        service, probe = self.make_service()
        gate = probe.gate_send(CANALE, 0)
        service.sync_source(CANALE)
        gate.wait_reached()
        self.assertFalse(service.wait_for_workers_nonblocking())
        gate.release()
        join_workers(service)
        self.assertTrue(service.wait_for_workers_nonblocking())


if __name__ == "__main__":
    unittest.main()
