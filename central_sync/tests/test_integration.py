import unittest
import os
import time
import threading
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch
from central_sync.integration.service import CentralSyncService
import httpx

class FakeApp:
    def __init__(self):
        self.catalog = MagicMock()
        self.streams = MagicMock()
        self.tvtun = MagicMock()
        self.log_calls = []

    def log_line(self, tag, message, label=None):
        self.log_calls.append((tag, message))

    @property
    def root(self):
        class FakeRoot:
            def after(self, delay, func, *args):
                pass
        return FakeRoot()

class TestCentralSyncService(unittest.TestCase):
    def setUp(self):
        self.app = FakeApp()
        self.maxDiff = None

    def _make_service(self, env=None):
        # Dacă env este None, folosim valori default valide pentru a activa serviciul
        if env is None:
            env = {
                CentralSyncService.ENV_API_URL: "https://api.com",
                CentralSyncService.ENV_BEARER_TOKEN: "token"
            }
        
        # Patch-uim os.environ doar în timpul creării serviciului
        with patch.dict(os.environ, env, clear=True):
            service = CentralSyncService(self.app)
        return service

    def _drain(self, service, timeout=3.0):
        start = time.monotonic()
        while time.monotonic() - start < timeout:
            if not service._worker_alive():
                return
            time.sleep(0.05)

    def test_disabled_without_config(self):
        service = self._make_service(env={})
        self.assertFalse(service.enabled)

    def test_enabled_with_config(self):
        service = self._make_service()
        self.assertTrue(service.enabled)

    def test_single_worker_per_source(self):
        service = self._make_service()
        # Blocăm send pentru a ține workerul activ
        with patch.object(service._client, "send_sync_payload") as mock_send:
            event = threading.Event()
            def side_effect(*args):
                event.wait()
                return {}
            mock_send.side_effect = side_effect
            
            service.sync_source("canale_tv_net")
            self.assertTrue(service._active_workers.get("canale_tv_net"))
            
            # O a doua solicitare nu creează un al doilea thread de start (dar setează rerun)
            with patch("threading.Thread") as mock_thread:
                service.sync_source("canale_tv_net")
                mock_thread.assert_not_called()
                self.assertTrue(service._rerun_requested.get("canale_tv_net"))
            
            event.set()
            self._drain(service)

    def test_coalescing(self):
        """Verifică faptul că solicitările multiple produc exact o resincronizare."""
        service = self._make_service()
        call_count = {"count": 0}
        event = threading.Event()

        def tracking_send(payload):
            call_count["count"] += 1
            if call_count["count"] == 1:
                event.wait()
            return {}

        with patch.object(service._client, "send_sync_payload", side_effect=tracking_send):
            service.sync_source("canale_tv_net")
            # Cereri suplimentare în timp ce prima rulează
            service.sync_source("canale_tv_net")
            service.sync_source("canale_tv_net")
            
            event.set()
            self._drain(service)
            
            # Total: 1 inițial + 1 coalesced
            self.assertEqual(call_count["count"], 2)

    def test_two_sources_independent(self):
        service = self._make_service()
        with patch.object(service._client, "send_sync_payload", return_value={}) as mock_send:
            service.sync_source("canale_tv_net")
            service.sync_source("tvtun")
            self._drain(service)
            self.assertEqual(mock_send.call_count, 2)

    def test_http_error_caught(self):
        service = self._make_service()
        with patch.object(service._client, "send_sync_payload") as mock_send:
            mock_send.side_effect = httpx.ConnectError("boom")
            service.sync_source("canale_tv_net")
            self._drain(service)
        
        logs = service.drain_logs()
        self.assertTrue(any(level == "ERROR" for level, _ in logs))

    def test_closing_no_new_requests(self):
        service = self._make_service()
        service.mark_closing()
        service.sync_source("canale_tv_net")
        self.assertFalse(service._active_workers.get("canale_tv_net", False))

    def test_no_resync_after_closing(self):
        service = self._make_service()
        event = threading.Event()
        call_count = {"count": 0}

        def tracking_send(payload):
            call_count["count"] += 1
            event.wait()
            return {}

        with patch.object(service._client, "send_sync_payload", side_effect=tracking_send):
            service.sync_source("canale_tv_net")
            # Solicităm resync, apoi închidem rapid
            service.sync_source("canale_tv_net")
            service.mark_closing()
            
            event.set()
            self._drain(service)
            
            # Ar trebui să fi rulat doar prima dată
            self.assertEqual(call_count["count"], 1)

if __name__ == "__main__":
    unittest.main()
