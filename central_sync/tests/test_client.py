import unittest
import json
import httpx
import logging
from unittest.mock import MagicMock, patch
from central_sync.client import CentralSyncClient, SyncConfig, HTTPError

class TestCentralSyncClient(unittest.TestCase):
    def setUp(self):
        self.config = SyncConfig(api_url="https://api.example.com", bearer_token="token123")
        self.client = CentralSyncClient(self.config)
        self.payload = {"scan_id": "123", "data": "test"}

    # 1. URL Validation Tests
    def test_url_http_rejected_for_non_local_host(self):
        with self.assertRaises(ValueError):
            CentralSyncClient(SyncConfig("http://api.com", "t"))

    def test_url_http_allowed_for_localhost(self):
        # Pas 7: HTTP e permis pentru localhost (test local, fără TLS).
        for url in ("http://localhost", "http://localhost:8080",
                    "http://127.0.0.1", "http://127.0.0.1:8080",
                    "http://[::1]", "http://[::1]:8080"):
            with self.subTest(url=url):
                client = CentralSyncClient(SyncConfig(url, "t"))
                self.assertIsNotNone(client)

    def test_url_https_allowed_for_localhost(self):
        client = CentralSyncClient(SyncConfig("https://localhost", "t"))
        self.assertIsNotNone(client)

    def test_url_https_allowed_for_regular_host(self):
        client = CentralSyncClient(SyncConfig("https://api.example.com", "t"))
        self.assertIsNotNone(client)

    def test_url_no_hostname(self):
        with self.assertRaises(ValueError):
            CentralSyncClient(SyncConfig("https:///path", "t"))

    def test_url_with_credentials(self):
        with self.assertRaises(ValueError):
            CentralSyncClient(SyncConfig("https://u:p@api.com", "t"))

    def test_url_with_query(self):
        with self.assertRaises(ValueError):
            CentralSyncClient(SyncConfig("https://api.com?a=1", "t"))

    def test_url_with_fragment(self):
        with self.assertRaises(ValueError):
            CentralSyncClient(SyncConfig("https://api.com#f", "t"))

    # 2. Config validation
    def test_config_invalid_types(self):
        with self.assertRaises(ValueError):
            CentralSyncClient(SyncConfig(api_url=123, bearer_token="t"))
        with self.assertRaises(ValueError):
            CentralSyncClient(SyncConfig(api_url="https://a.com", bearer_token=None))
        with self.assertRaises(ValueError):
            CentralSyncClient(SyncConfig(api_url="   ", bearer_token="t"))

    # 3. HTTP Client Logic
    @patch("httpx.Client")
    def test_send_success(self, mock_client_class):
        mock_client = MagicMock()
        mock_response = MagicMock()
        mock_response.raise_for_status.return_value = None
        mock_response.json.return_value = {"status": "ok"}
        mock_client.__enter__.return_value.post.return_value = mock_response
        mock_client_class.return_value = mock_client

        result = self.client.send_sync_payload(self.payload)
        
        self.assertEqual(result, {"status": "ok"})
        # Check constructor calls
        mock_client_class.assert_called_with(timeout=30.0, verify=True)
        # Check endpoint and payload
        args, kwargs = mock_client.__enter__.return_value.post.call_args
        self.assertEqual(args[0], "https://api.example.com/api/scanner/sync")
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer token123")
        self.assertNotIn("token123", args[0])
        self.assertEqual(json.loads(kwargs["content"]), self.payload)

    @patch("httpx.Client")
    def test_timeout_error(self, mock_client_class):
        mock_client = MagicMock()
        mock_client.__enter__.return_value.post.side_effect = httpx.TimeoutException("timeout")
        mock_client_class.return_value = mock_client
        with self.assertRaises(TimeoutError):
            self.client.send_sync_payload(self.payload)

    @patch("httpx.Client")
    def test_connect_error(self, mock_client_class):
        mock_client = MagicMock()
        mock_client.__enter__.return_value.post.side_effect = httpx.ConnectError("conn")
        mock_client_class.return_value = mock_client
        with self.assertRaises(ConnectionError):
            self.client.send_sync_payload(self.payload)

    @patch("httpx.Client")
    def test_http_400(self, mock_client_class):
        mock_client = MagicMock()
        mock_response = MagicMock()
        mock_response.status_code = 400
        mock_response.raise_for_status.side_effect = httpx.HTTPStatusError("400", request=MagicMock(), response=mock_response)
        mock_client.__enter__.return_value.post.return_value = mock_response
        mock_client_class.return_value = mock_client
        with self.assertRaises(HTTPError) as cm:
            self.client.send_sync_payload(self.payload)
        self.assertEqual(cm.exception.status_code, 400)

    @patch("httpx.Client")
    def test_http_500(self, mock_client_class):
        mock_client = MagicMock()
        mock_response = MagicMock()
        mock_response.status_code = 500
        mock_response.raise_for_status.side_effect = httpx.HTTPStatusError("500", request=MagicMock(), response=mock_response)
        mock_client.__enter__.return_value.post.return_value = mock_response
        mock_client_class.return_value = mock_client
        with self.assertRaises(HTTPError) as cm:
            self.client.send_sync_payload(self.payload)
        self.assertEqual(cm.exception.status_code, 500)

    @patch("httpx.Client")
    def test_invalid_json(self, mock_client_class):
        mock_client = MagicMock()
        mock_response = MagicMock()
        mock_response.json.side_effect = json.JSONDecodeError("msg", "doc", 0)
        mock_client.__enter__.return_value.post.return_value = mock_response
        mock_client_class.return_value = mock_client
        with self.assertRaises(ValueError):
            self.client.send_sync_payload(self.payload)

    @patch("httpx.Client")
    def test_invalid_json_type(self, mock_client_class):
        mock_client = MagicMock()
        mock_response = MagicMock()
        mock_response.json.return_value = ["not", "a", "dict"]
        mock_client.__enter__.return_value.post.return_value = mock_response
        mock_client_class.return_value = mock_client
        with self.assertRaises(ValueError):
            self.client.send_sync_payload(self.payload)

    @patch("httpx.Client")
    def test_invalid_json_string(self, mock_client_class):
        mock_client = MagicMock()
        mock_response = MagicMock()
        mock_response.json.return_value = "just a string"
        mock_client.__enter__.return_value.post.return_value = mock_response
        mock_client_class.return_value = mock_client
        with self.assertRaises(ValueError):
            self.client.send_sync_payload(self.payload)

    # Security tests
    def test_token_not_in_log_or_exception(self):
        token = "secret123"
        client = CentralSyncClient(SyncConfig("https://api.com", token))
        
        with patch("httpx.Client") as mock_client_class, \
             self.assertLogs("central_sync.client", level="ERROR") as cm:
            mock_client = MagicMock()
            mock_response = MagicMock()
            mock_response.status_code = 401
            mock_response.text = "SECRET_SERVER_RESPONSE_BODY"
            mock_response.raise_for_status.side_effect = httpx.HTTPStatusError("401", request=MagicMock(), response=mock_response)
            mock_client.__enter__.return_value.post.return_value = mock_response
            mock_client_class.return_value = mock_client

            with self.assertRaises(HTTPError) as e:
                client.send_sync_payload(self.payload)

            self.assertEqual(e.exception.status_code, 401)
            self.assertNotIn(token, str(e.exception))
            self.assertNotIn("SECRET_SERVER_RESPONSE_BODY", str(e.exception))

            # Check logs
            for log in cm.output:
                self.assertNotIn(token, log)

if __name__ == "__main__":
    unittest.main()
