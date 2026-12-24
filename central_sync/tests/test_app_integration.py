"""Metodele REALE ale `App` legate de Central Sync: `_drain_events`, `_await_shutdown`.

`App.__new__(App)` construiește instanța fără fereastră Tk (nu se apelează `__init__`); se
setează doar atributele pe care le citesc metodele testate. `CentralSyncService` e cel real,
cu workeri reali; doar trimiterea HTTP e înlocuită.
"""

from __future__ import annotations

import os
import queue
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("TVTESTER_HOME", tempfile.mkdtemp(prefix="tvtester-test-"))

from central_sync.integration.service import CentralSyncService  # noqa: E402
from central_sync.tests.test_integration import CANALE, FakeApp, Probe, join_workers  # noqa: E402
from tvtester.config import POLL_MS  # noqa: E402
from tvtester.models import Event, Kind  # noqa: E402
from tvtester.ui.app import App  # noqa: E402


class AppTestCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.fake = FakeApp(Path(tmp.name))
        self.fake.add_canale_channel("ch1", "https://cdn.example/a.m3u8")

        env = {CentralSyncService.ENV_API_URL: "https://api.example",
               CentralSyncService.ENV_BEARER_TOKEN: "token"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.service = CentralSyncService(self.fake)
        self.probe = Probe(self.service)
        self.addCleanup(self._stop_service)

        self.ui_thread = threading.current_thread()
        self.logged: list[tuple[tuple, threading.Thread]] = []

        app = App.__new__(App)                    # fără Tk
        app.events = queue.Queue()
        app._closing = False
        app.central_sync = self.service
        app.root = mock.Mock()
        app.log = mock.Mock()                     # panoul de log
        app.status_var = mock.Mock()
        app.tabs = []
        app.browser = mock.Mock()
        app.browser.is_alive.return_value = False
        real_log_line = app.log_line              # App.log_line REAL, doar cu evidența threadului

        def recording_log_line(*args, **kwargs):
            self.logged.append((args, threading.current_thread()))
            return real_log_line(*args, **kwargs)

        app.log_line = recording_log_line
        self.app = app

    def _stop_service(self) -> None:
        self.probe.release_all()
        self.service.mark_closing()
        join_workers(self.service)


class TestDrainEvents(AppTestCase):

    def test_drains_central_sync_logs_when_no_new_events(self):
        self.assertTrue(self.app.events.empty())
        self.service._log_queue.put(("INFO", "mesaj 1"))
        self.service._log_queue.put(("ERROR", "mesaj 2"))

        self.app._drain_events()

        self.app.log.line.assert_has_calls([
            mock.call("INFO", "mesaj 1", None),
            mock.call("ERROR", "mesaj 2", None),
        ])
        self.assertEqual(self.service.drain_logs(), [], "coada a fost golită")
        self.app.root.after.assert_called_once_with(POLL_MS, self.app._drain_events)

    def test_drains_events_and_logs_together(self):
        self.app.events.put(Event(Kind.STATUS, "stare nouă"))
        self.service._log_queue.put(("INFO", "din worker"))

        self.app._drain_events()

        self.app.status_var.set.assert_called_once_with("stare nouă")
        logged_messages = [args[1] for args, _t in self.logged]
        self.assertEqual(logged_messages, ["stare nouă", "din worker"])
        self.assertTrue(self.app.events.empty())

    def test_worker_logs_reach_log_line_only_from_ui_thread(self):
        with mock.patch.object(self.service._client, "send_sync_payload",
                               side_effect=RuntimeError("API căzut")):
            self.service.sync_source(CANALE)
            join_workers(self.service)

        self.assertEqual(self.logged, [], "workerul nu are voie să apeleze log_line")

        self.app._drain_events()                  # «threadul UI» = threadul testului

        self.assertEqual(len(self.logged), 1)
        args, thread = self.logged[0]
        self.assertEqual(args[0], "ERROR")
        self.assertIn("API căzut", str(args[1]))
        self.assertIs(thread, self.ui_thread)
        self.assertNotEqual(thread.name, f"sync-{CANALE}")

    def test_logs_not_drained_while_closing(self):
        self.app._closing = True
        self.service._log_queue.put(("INFO", "târziu"))
        self.app._drain_events()
        self.assertEqual(self.logged, [])


class TestAwaitShutdown(AppTestCase):

    def _call_without_blocking(self, deadline: float) -> None:
        """Rulează `_await_shutdown` și eșuează dacă folosește sleep() sau join()."""
        with mock.patch.object(time, "sleep", side_effect=AssertionError("sleep interzis")), \
             mock.patch.object(threading.Thread, "join", side_effect=AssertionError("join interzis")):
            self.app._await_shutdown(deadline)

    def test_reschedules_with_root_after_while_worker_is_active(self):
        gate = self.probe.gate_send(CANALE, 0)
        self.service.sync_source(CANALE)
        gate.wait_reached()
        deadline = time.monotonic() + 60

        self._call_without_blocking(deadline)

        self.app.root.after.assert_called_once_with(100, self.app._await_shutdown, deadline)
        self.app.root.destroy.assert_not_called()

        gate.release()
        join_workers(self.service)

    def test_destroys_without_further_waiting_when_workers_finished(self):
        self.service.sync_source(CANALE)
        join_workers(self.service)

        self._call_without_blocking(time.monotonic() + 60)

        self.app.root.destroy.assert_called_once_with()
        self.app.root.after.assert_not_called()

    def test_full_cycle_active_then_finished(self):
        gate = self.probe.gate_send(CANALE, 0)
        self.service.sync_source(CANALE)
        gate.wait_reached()
        deadline = time.monotonic() + 60

        self._call_without_blocking(deadline)
        self.app.root.destroy.assert_not_called()

        gate.release()
        join_workers(self.service)
        self._call_without_blocking(deadline)

        self.app.root.after.assert_called_once()
        self.app.root.destroy.assert_called_once_with()

    def test_chrome_still_alive_reschedules(self):
        self.app.browser.is_alive.return_value = True
        deadline = time.monotonic() + 60
        self._call_without_blocking(deadline)
        self.app.root.after.assert_called_once_with(100, self.app._await_shutdown, deadline)
        self.app.root.destroy.assert_not_called()

    def test_destroys_after_deadline_even_if_worker_still_active(self):
        gate = self.probe.gate_send(CANALE, 0)
        self.service.sync_source(CANALE)
        gate.wait_reached()

        self._call_without_blocking(time.monotonic() - 1)

        self.app.root.destroy.assert_called_once_with()
        self.app.root.after.assert_not_called()
        gate.release()
        join_workers(self.service)


if __name__ == "__main__":
    unittest.main()


class TestPeriodicSyncIsWired(unittest.TestCase):
    """Regresie: `start_periodic_sync()` exista, dar nu era apelat nicăieri în aplicație."""

    def test_app_starts_periodic_sync_after_creating_the_service(self):
        source = (Path(__file__).resolve().parents[2] / "tvtester" / "ui" / "app.py").read_text(encoding="utf-8")
        create = source.index("self.central_sync = CentralSyncService(self)")
        self.assertIn("self.central_sync.start_periodic_sync()", source[create:create + 400])
