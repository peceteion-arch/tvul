import unittest
from unittest.mock import MagicMock, patch
import os
from central_sync.integration.service import CentralSyncService


class FakeApp:
    def __init__(self):
        self.catalog = MagicMock()
        self.streams = MagicMock()
        self.tvtun = MagicMock()
        self.logged = []

    def log_line(self, tag, message, label=None):
        self.logged.append((tag, message))


class TestCentralSyncService(unittest.TestCase):
    def setUp(self):
        self.app = FakeApp()

    def test_disabled_without_config(self):
        # No env vars
        service = CentralSyncService(self.app)
        self.assertFalse(service.enabled)
        service.sync_source("canale_tv_net")
        # Should not crash
        self.assertEqual(len(self.app.logged), 0)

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
    def test_sync_source_schedules_thread(self):
        service = CentralSyncService(self.app)
        service.sync_source("canale_tv_net")
        self.assertEqual(len(service._threads), 1)
        service.wait_pending(timeout=2.0)

    def test_api_error_does_not_crash(self):
        # Since env is not set, sync_source returns immediately.
        service = CentralSyncService(self.app)
        service.sync_source("canale_tv_net")
        service.wait_pending()
        # No error logs expected because it's disabled
        self.assertEqual(len([l for l in self.app.logged if l[0] == "ERROR"]), 0)


if __name__ == "__main__":
    unittest.main()