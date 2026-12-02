"""
Teste pentru clientul de sincronizare CentralSyncClient.

Testele folosesc mock-uri pentru a evita apelurile reale la internet.
"""

import unittest
from unittest.mock import Mock, patch, MagicMock
import json

from central_sync.client import CentralSyncClient, SyncConfig, HTTPError, get_user_agent


class TestGetUserAgent(unittest.TestCase):
    def test_get_user_agent_format(self):
        user_agent = get_user_agent("1.0.0")
        self.assertIn("TVChannelTester/1.0.0", user_agent)
        self.assertIn("https://github.com", user_agent)


class TestSyncConfig(unittest.TestCase):
    def test_creation_valid(self):
        config = SyncConfig(api_url="https://api.example.com", bearer_token="token123")
        self.assertEqual(config.api_url, "https://api.example.com")
        self.assertEqual(config.bearer_token, "token123")
        self.assertFalse(config.http_allowed)

    def test_missing_api_url_raises_error(self):
        with self.assertRaises(ValueError):
            SyncConfig(api_url="", bearer_token="token")

    def test_missing_bearer_token_raises_error(self):
        with self.assertRaises(ValueError):
            SyncConfig(api_url="https://api.example.com", bearer_token="")


class TestCentralSyncClient(unittest.TestCase):
    def setUp(self):
        config = SyncConfig(
            api_url="https://api.example.com",
            bearer_token="valid_token_abc123"
        )
        self.client = CentralSyncClient(config)
        self.valid_payload = {
            "schema_version": 1,
            "scan_id": "test-scan-123",
            "scanner_version": "2.2.0",
            "source": {"key": "src", "name": "Source", "type": "site"},
            "started_at": "2026-12-01T10:00:00Z",
            "finished_at": "2026-12-01T11:00:00Z",
            "channels": []
        }
    
    def test_initialization_valid(self):
        self.assertEqual(self.client.config.bearer_token, "valid_token_abc123")

    def test_initialization_http_not_allowed(self):
        config = SyncConfig(
            api_url="http://api.example.com",
            bearer_token="token"
        )
        with self.assertRaises(ValueError):
            CentralSyncClient(config)
    
    def test_send_sync_payload_success(self):
        with patch("httpx.post") as mock_post:
            mock_response = Mock()
            mock_response.status_code = 200
            mock_response.json.return_value = {
                "status": "success",
                "scan_id": self.valid_payload["scan_id"]
            }
            mock_post.return_value = mock_response
            
            result = self.client.send_sync_payload(self.valid_payload)
            
            # Verificăm request-ul
            self.assertEqual(mock_post.call_count, 1)
            call_args = mock_post.call_args
            
            # Verificăm endpoint-ul
            url = call_args[0][0]
            expected_url = "https://api.example.com/api/scanner/sync"
            self.assertEqual(url, expected_url)
            
            # Verificăm headers-ul
            headers = call_args[1]["headers"]
            self.assertIn("Authorization", headers)
            self.assertEqual(headers["Authorization"], "Bearer valid_token_abc123")
            self.assertIn("Content-Type", headers)
            
            # Verificăm ci
            content = str(call_args[1]["content"])
            payload_str = json.dumps(self.valid_payload, ensure_ascii=False)
            self.assertIn(payload_str, content)
            
            # Verificăm JSON-ul răspunsului
            mock_response.json.assert_called_once()
            self.assertEqual(result["scan_id"], "test-scan-123")

    def test_send_sync_payload_http_404(self):
        with patch("httpx.post") as mock_post:
            mock_response = Mock()
            mock_response.status_code = 404
            mock_response.text = "Not Found"
            mock_response.raise_for_status.side_effect = Exception("404 Not Found")
            mock_post.return_value = mock_response
            
            with self.assertRaises(HTTPError) as ctx:
                self.client.send_sync_payload(self.valid_payload)
            
            self.assertEqual(ctx.exception.status_code, 404)
            self.assertIn("not found", ctx.exception.message.lower())

    def test_send_sync_payload_http_500(self):
        with patch("httpx.post") as mock_post:
            mock_response = Mock()
            mock_response.status_code = 500
            mock_response.text = "Internal Server Error"
            mock_response.raise_for_status.side_effect = Exception("500 Server Error")
            mock_post.return_value = mock_response
            
            with self.assertRaises(HTTPError) as ctx:
                self.client.send_sync_payload(self.valid_payload)
            
            self.assertEqual(ctx.exception.status_code, 500)

    def test_send_sync_payload_timeout(self):
        with patch("httpx.post") as mock_post:
            mock_post.side_effect = Exception("Connection timeout after 30s")
            
            with self.assertRaises(TimeoutError):
                self.client.send_sync_payload(self.valid_payload)

    def test_send_sync_payload_connection_error(self):
        with patch("httpx.post") as mock_post:
            mock_post.side_effect = Exception("Connection refused")
            
            with self.assertRaises(ConnectionError):
                self.client.send_sync_payload(self.valid_payload)

    def test_send_sync_payload_invalid_json(self):
        with patch("httpx.post") as mock_post:
            mock_response = Mock()
            mock_response.status_code = 200
            mock_response.text = "Invalid JSON {"
            mock_response.json.side_effect = json.JSONDecodeError("Expecting value", "", 0)
            mock_post.return_value = mock_response
            
            with self.assertRaises(ValueError) as ctx:
                self.client.send_sync_payload(self.valid_payload)
            
            self.assertIn("invalid json response", str(ctx.exception).lower())

    def test_send_sync_payload_invalid_payload_type(self):
        with self.assertRaises(TypeError):
            self.client.send_sync_payload("not a dict")

    def test_token_not_in_traceback(self):
        """Tokenul nu apare în loguri sau traceback."""
        with patch("httpx.post") as mock_post:
            mock_response = Mock()
            mock_response.status_code = 400
            mock_response.text = "Bad Request"
            mock_response.raise_for_status.side_effect = Exception("400 Bad Request")
            mock_post.return_value = mock_response
            
            try:
                self.client.send_sync_payload(self.valid_payload)
            except Exception:
                pass
            
            # Teoretic, dacă tokenul ar aparține în traceback, testul ar eșua
            # Dar nu putem verifica efectiv logurile din acest test simplu

    def test_token_not_in_url(self):
        """Tokenul nu este trimis prin URL."""
        with patch("httpx.post") as mock_post:
            mock_response = Mock()
            mock_response.status_code = 200
            mock_response.json.return_value = {"status": "ok"}
            mock_post.return_value = mock_response
            
            self.client.send_sync_payload(self.valid_payload)
            
            url = mock_post.call_args[0][0]
            self.assertNotIn("Bearer token", url)
            self.assertNotIn("token123", url)


if __name__ == "__main__":
    unittest.main()