"""
Teste pentru orchestratorul de sincronizare.
"""

import unittest
from datetime import datetime, timezone, timedelta
from unittest.mock import MagicMock, patch
from central_sync.orchestrator import CentralSyncOrchestrator
from central_sync.client import CentralSyncClient, SyncConfig, HTTPError
from central_sync.sources.registry import SourceRegistry
from central_sync.sources.base import BaseSourceAdapter


class MockAdapter(BaseSourceAdapter):
    def __init__(self, key, name, payload):
        self._key = key
        self._name = name
        self._payload = payload
        self.call_count = 0
        self.last_args = None

    @property
    def source_key(self) -> str:
        return self._key

    @property
    def source_name(self) -> str:
        return self._name

    @property
    def source_type(self) -> str:
        return "website"

    def collect_channels(self):
        return []

    def build_payload(self, started_at, finished_at, scan_id=None):
        self.call_count += 1
        self.last_args = (started_at, finished_at, scan_id)
        # Simulăm un payload care conține cheia sursei
        import copy
        p = copy.deepcopy(self._payload)
        if "source" not in p:
            p["source"] = {"key": self._key, "name": self._name, "type": "website"}
        else:
            p["source"]["key"] = self._key
            p["source"]["name"] = self._name
            p["source"]["type"] = "website"
        p["scan_id"] = scan_id
        return p


class TestCentralSyncOrchestrator(unittest.TestCase):
    def setUp(self):
        self.registry = SourceRegistry()
        self.config = SyncConfig(api_url="https://api.example.com", bearer_token="token123")
        self.client = CentralSyncClient(self.config)
        self.orchestrator = CentralSyncOrchestrator(self.registry, self.client)

        self.start = datetime.now(timezone.utc)
        self.end = self.start + timedelta(hours=1)

    # 1. Constructor valid
    def test_constructor_valid(self):
        self.assertEqual(self.orchestrator._registry, self.registry)
        self.assertEqual(self.orchestrator._client, self.client)

    # 2. Tipuri invalide
    def test_constructor_invalid_registry(self):
        with self.assertRaises(TypeError):
            CentralSyncOrchestrator("not a registry", self.client)

    def test_constructor_invalid_client(self):
        with self.assertRaises(TypeError):
            CentralSyncOrchestrator(self.registry, "not a client")

    # 3. Toate sursele sunt procesate
    def test_all_sources_processed(self):
        adapter_a = MockAdapter("source_a", "Source A", {"channels": [], "source": {}})
        adapter_b = MockAdapter("source_b", "Source B", {"channels": [], "source": {}})

        self.registry.register(adapter_a)
        self.registry.register(adapter_b)

        with patch.object(self.client, "send_sync_payload") as mock_send:
            mock_send.return_value = {"status": "ok"}

            self.orchestrator.sync_all(self.start, self.end)

            self.assertEqual(adapter_a.call_count, 1)
            self.assertEqual(adapter_b.call_count, 1)
            self.assertEqual(mock_send.call_count, 2)

    # 4. Payload separat pentru fiecare sursă
    def test_separate_payloads(self):
        payload_a = {"channels": ["channel_a"], "source": {"key": "source_a"}}
        payload_b = {"channels": ["channel_b"], "source": {"key": "source_b"}}

        adapter_a = MockAdapter("source_a", "Source A", payload_a)
        adapter_b = MockAdapter("source_b", "Source B", payload_b)

        self.registry.register(adapter_a)
        self.registry.register(adapter_b)

        with patch.object(self.client, "send_sync_payload") as mock_send:
            mock_send.return_value = {"status": "ok"}

            self.orchestrator.sync_all(self.start, self.end)

            self.assertEqual(mock_send.call_count, 2)
            sent_payloads = [call[0][0] for call in mock_send.call_args_list]
            self.assertIn(payload_a["channels"][0], sent_payloads[0]["channels"])
            self.assertIn(payload_b["channels"][0], sent_payloads[1]["channels"])

    # 5. Același scan_id
    def test_same_scan_id(self):
        adapter_a = MockAdapter("source_a", "Source A", {"channels": [], "source": {}})
        adapter_b = MockAdapter("source_b", "Source B", {"channels": [], "source": {}})

        self.registry.register(adapter_a)
        self.registry.register(adapter_b)

        with patch.object(self.client, "send_sync_payload"):
            self.orchestrator.sync_all(self.start, self.end, scan_id="scan-123")

            self.assertEqual(adapter_a.last_args[2], "scan-123")
            self.assertEqual(adapter_b.last_args[2], "scan-123")

    # 6. Același timestamp
    def test_same_timestamps(self):
        adapter_a = MockAdapter("source_a", "Source A", {"channels": [], "source": {}})
        adapter_b = MockAdapter("source_b", "Source B", {"channels": [], "source": {}})

        self.registry.register(adapter_a)
        self.registry.register(adapter_b)

        with patch.object(self.client, "send_sync_payload"):
            self.orchestrator.sync_all(self.start, self.end)

            self.assertIs(adapter_a.last_args[0], self.start)
            self.assertIs(adapter_a.last_args[1], self.end)
            self.assertIs(adapter_b.last_args[0], self.start)
            self.assertIs(adapter_b.last_args[1], self.end)

    # 7. Client unic
    def test_single_client_instance(self):
        adapter_a = MockAdapter("source_a", "Source A", {"channels": [], "source": {}})
        self.registry.register(adapter_a)

        with patch.object(self.client, "send_sync_payload") as mock_send:
            mock_send.return_value = {"status": "ok"}
            self.orchestrator.sync_all(self.start, self.end)

            # Clientul unic este apelat de fiecare dată
            self.assertEqual(mock_send.call_count, 1)
            self.assertIsInstance(self.orchestrator._client, CentralSyncClient)

    # 8. Sursele nu se amestecă
    def test_no_source_mixing(self):
        payload_a = {"channels": ["channel_a"], "source": {"key": "source_a"}}
        payload_b = {"channels": ["channel_b"], "source": {"key": "source_b"}}

        adapter_a = MockAdapter("source_a", "Source A", payload_a)
        adapter_b = MockAdapter("source_b", "Source B", payload_b)

        self.registry.register(adapter_a)
        self.registry.register(adapter_b)

        with patch.object(self.client, "send_sync_payload") as mock_send:
            mock_send.return_value = {"status": "ok"}
            self.orchestrator.sync_all(self.start, self.end)

            sent_payloads = [call[0][0] for call in mock_send.call_args_list]

            # Verificăm că payload-ul A nu conține canalele B
            self.assertNotIn("channel_b", sent_payloads[0]["channels"])
            # Verificăm că payload-ul B nu conține canalele A
            self.assertNotIn("channel_a", sent_payloads[1]["channels"])

    # 9. Eroare la build_payload
    def test_build_payload_error(self):
        adapter_a = MockAdapter("source_a", "Source A", {"channels": [], "source": {}})

        # Simulăm o eroare la build_payload
        adapter_a.build_payload = MagicMock(side_effect=Exception("build failed"))
        self.registry.register(adapter_a)

        with self.assertRaises(Exception) as cm:
            self.orchestrator.sync_all(self.start, self.end)

        self.assertIn("build failed", str(cm.exception))

    # 10. Eroare la send_sync_payload
    def test_send_payload_error(self):
        adapter_a = MockAdapter("source_a", "Source A", {"channels": [], "source": {}})
        self.registry.register(adapter_a)

        with patch.object(self.client, "send_sync_payload", side_effect=HTTPError(500, "Server error")):
            with self.assertRaises(HTTPError):
                self.orchestrator.sync_all(self.start, self.end)

    # 11. Registry gol
    def test_empty_registry(self):
        with patch.object(self.client, "send_sync_payload") as mock_send:
            result = self.orchestrator.sync_all(self.start, self.end)

            self.assertEqual(result, {})
            mock_send.assert_not_called()

    # 12. scan_id None
    def test_scan_id_none(self):
        adapter_a = MockAdapter("source_a", "Source A", {"channels": [], "source": {}})
        self.registry.register(adapter_a)

        with patch.object(self.client, "send_sync_payload"):
            self.orchestrator.sync_all(self.start, self.end)

            # Verificăm că scan_id este transmis ca None
            self.assertIsNone(adapter_a.last_args[2])


if __name__ == "__main__":
    unittest.main()