import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from central_sync.integration.service import CentralSyncService
from central_sync.tests.test_integration import FakeApp, Probe, CANALE
from tvtester.catalog.entries import ST_OK

class TestServiceOrder(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.folder = Path(self.tmp.name)
        self.app = FakeApp(self.folder)

        env = {
            "TVTESTER_CENTRAL_API_URL": "https://api.example",
            "TVTESTER_CENTRAL_BEARER_TOKEN": "token"
        }
        with mock.patch.dict(os.environ, env, clear=True):
            self.service = CentralSyncService(self.app)
        self.probe = Probe(self.service)
        self.addCleanup(self.service.mark_closing)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_order_build_send_log(self):
        """Verifică ordinea: build_payload -> send_sync_payload -> log queue."""
        # We use an event to block the 'send' call to ensure we can check state in between
        send_called = threading.Event()
        finish_send = threading.Event()

        def mocked_send(payload):
            send_called.set()
            finish_send.wait(timeout=2)
            return {}

        self.service._client.send_sync_payload = mocked_send

        # 1. Start sync
        self.service.sync_source(CANALE)

        # 2. Wait until 'send' is called
        self.assertTrue(send_called.wait(timeout=2), "send_sync_payload was never called")

        # 3. Check that log is NOT in queue yet (since send hasn't finished)
        logs_before = self.service.drain_logs()
        self.assertEqual(len(logs_before), 0, "Log should not be present before send finishes")

        # 4. Allow 'send' to finish
        finish_send.set()

        # We need to give the worker a tiny bit of time to finish the loop and reach the log line
        # The worker loop: run_one_sync -> with lock: if rerun... else: break -> finally: discard thread
        # The log is inside run_one_sync.

        # Since the worker is a thread, we might need to wait for it to actually reach the log line.
        # Instead of sleep, we can check the log queue in a loop.
        import time
        start_wait = time.monotonic()
        found_log = False
        while time.monotonic() - start_wait < 2:
            logs = self.service.drain_logs()
            if any(lvl == "INFO" and "finalizată" in msg for lvl, msg in logs):
                found_log = True
                break
            time.sleep(0.05)

        self.assertTrue(found_log, "INFO log was not found in queue after send finished")

if __name__ == "__main__":
    unittest.main()
