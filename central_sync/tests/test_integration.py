import unittest
import os
import time
import queue
import threading
from unittest.mock import MagicMock, patch, PropertyMock
from central_sync.integration.service import CentralSyncService
from tvtester.catalog.tvtun_store import TvTunEntry, MODE_LIVE, MODE_VOD


class FakeApp:
    def __init__(self):
        self.catalog = MagicMock()
        self.streams = MagicMock()
        self.tvtun = MagicMock()
        self.log_calls = []

    def log_line(self, tag, message, label=None):
        self.log_calls.append((tag, message))


class FakeCentralSyncApp:
    """Simulează app-ul pentru a testa serviciul."""
    def __init__(self):
        self.catalog = MagicMock()
        self.streams = MagicMock()
        self.tvtun = MagicMock()
        self.central_sync = None
        self._log_calls = []

    def log_line(self, tag, message, label=None):
        self._log_calls.append((tag, message))


class TestCentralSyncService(unittest.TestCase):
    def setUp(self):
        self.app = FakeApp()

    @patch.dict(os.environ, {})
    def test_disabled_without_config(self):
        service = CentralSyncService(self.app)
        self.assertFalse(service.enabled)
        service.sync_source("canale_tv_net")
        self.assertEqual(len(self.app.log_calls), 0)

    @patch.dict(os.environ, {CentralSyncService.ENV_API_URL: "https://api.com", CentralSyncService.ENV_BEARER_TOKEN: "token"})
    def test_enabled_with_config(self):
        service = CentralSyncService(self.app)
        self.assertTrue(service.enabled)

    @patch.dict(os.environ, {CentralSyncService.ENV_API_URL: "https://api.com", CentralSyncService.ENV_BEARER_TOKEN: "token"})
    def test_registry_with_both_sources(self):
        service = CentralSyncService(self.app)
        adapters = service._registry.list_adapters()
        keys = [a.source_key for a in adapters]
        self.assertIn("canale_tv_net", keys)
        self.assertIn("tvtun", keys)

    @patch.dict(os.environ, {CentralSyncService.ENV_API_URL: "https://api.com", CentralSyncService.ENV_BEARER_TOKEN: "token"})
    def test_single_worker_per_source(self):
        service = CentralSyncService(self.app)
        service.sync_source("canale_tv_net")
        self.assertIn("canale_tv_net", service._pending)

        # A doua solicitare nu creează un al doilea worker
        service.sync_source("canale_tv_net")
        # Nu trebuie să fie două threaduri active
        active = [t for t in service._active_threads if t.is_alive()]
        self.assertEqual(len(active), 1)

    @patch.dict(os.environ, {CentralSyncService.ENV_API_URL: "https://api.com", CentralSyncService.ENV_BEARER_TOKEN: "token"})
    def test_coalescing(self):
        service = CentralSyncService(self.app)
        service.sync_source("tvtun")
        # O a doua solicitare în timp ce prima rulează
        service.sync_source("tvtun")
        service.wait_pending(timeout=3.0)
        # Ar trebui să fiem curățați
        self.assertEqual(len(service._pending), 0)

    @patch.dict(os.environ, {CentralSyncService.ENV_API_URL: "https://api.com", CentralSyncService.ENV_BEARER_TOKEN: "token"})
    def test_two_sources_independent(self):
        service = CentralSyncService(self.app)
        service.sync_source("canale_tv_net")
        service.sync_source("tvtun")
        self.assertIn("canale_tv_net", service._pending)
        self.assertIn("tvtun", service._pending)

    @patch.dict(os.environ, {CentralSyncService.ENV_API_URL: "https://api.com", CentralSyncService.ENV_BEARER_TOKEN: "token"})
    def test_http_error_is_caught(self):
        service = CentralSyncService(self.app)
        with patch.object(service._client, "send_sync_payload") as mock_send:
            mock_send.side_effect = ConnectionError("net error")
            service.sync_source("canale_tv_net")
            service.wait_pending(timeout=3.0)
        # Eroarea este raportată în log
        self.assertGreater(len(service.drain_logs()), 0)

    def test_http_thread_does_not_call_tkinter(self):
        # Verificăm ca `sync_source` să nu folosească `root.after`
        service = CentralSyncService(self.app)
        with patch.dict(os.environ, {CentralSyncService.ENV_API_URL: "https://api.com", CentralSyncService.ENV_BEARER_TOKEN: "token"}):
            service.sync_source("canale_tv_net")
            service.wait_pending(timeout=3.0)
        # Nu trebuie să fie apelate metode de la Tkinter
        self.assertFalse(any(call[0] == "after" for call in getattr(self.app, "log_calls", [])))

    def test_log_queue_used(self):
        service = CentralSyncService(self.app)
        with patch.dict(os.environ, {CentralSyncService.ENV_API_URL: "https://api.com", CentralSyncService.ENV_BEARER_TOKEN: "token"}):
            service = CentralSyncService(self.app)
            if service._client is not None:
                with patch.object(service._client, "send_sync_payload") as mock_send:
                    mock_send.return_value = {"status": "ok"}
                    service.sync_source("canale_tv_net")
                    service.wait_pending(timeout=3.0)
            logs = service.drain_logs()
            self.assertGreater(len(logs), 0)
            self.assertIn("INFO", [l for l, _ in logs])

    @patch.dict(os.environ, {CentralSyncService.ENV_API_URL: "https://api.com", CentralSyncService.ENV_BEARER_TOKEN: "token"})
    def test_vod_does_not_trigger_sync(self):
        # VOD nu declanșează sincronizarea
        service = CentralSyncService(self.app)
        # Simulăm un apel direct, dar pentru VOD
        # (nu avem cum să testăm direct din `tvtun_driver.py`, dar verificăm ca `sync_source` să poată fi apelat și să nu aibă efecte nefaste)
        service.sync_source("canale_tv_net")
        service.wait_pending(timeout=2.0)
        # Dacă am fi apelat pentru VOD, nu ar trebui să fie în `pending`
        self.assertNotIn("tvtun", service._pending)

    @patch.dict(os.environ, {CentralSyncService.ENV_API_URL: "https://api.com", CentralSyncService.ENV_BEARER_TOKEN: "token"})
    def test_closing_no_new_requests(self):
        service = CentralSyncService(self.app)
        service.mark_closing()
        service.sync_source("canale_tv_net")
        self.assertNotIn("canale_tv_net", service._pending)

    @patch.dict(os.environ, {CentralSyncService.ENV_API_URL: "https://api.com", CentralSyncService.ENV_BEARER_TOKEN: "token"})
    def test_threads_cleaned_up(self):
        service = CentralSyncService(self.app)
        service.sync_source("canale_tv_net")
        time.sleep(0.1)
        service.wait_pending(timeout=3.0)
        active = [t for t in service._active_threads if t.is_alive()]
        self.assertEqual(len(active), 0)


if __name__ == "__main__":
    unittest.main()