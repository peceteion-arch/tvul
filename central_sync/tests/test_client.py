import unittest
import json
import httpx
from unittest.mock import MagicMock, patch
from central_sync.client import CentralSyncClient, SyncConfig, HTTPError

class TestCentralSyncClient(unittest.TestCase):
    def setUp(self):
        self.config = SyncConfig(api_url="https://api.example.com", bearer_token="token123")
        self.client = CentralSyncClient(self.config)
        self.payload = {"scan_id": "123", "data": "test"}

    def test_init_invalid_url(self):
        with self.assertRaises(ValueError):
            CentralSyncClient(SyncConfig("http://api.com", "t"))
        with self.assertRaises(ValueError):
            CentralSyncClient(SyncConfig("https://api.com/path?q=1", "t"))
        with self.assertRaises(ValueError):
            CentralSyncClient(SyncConfig("https://user:pass@api.com", "t"))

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
        mock_client.__enter__.return_value.post.assert_called_once()
        args, kwargs = mock_client.__enter__.return_value.post.call_args
        self.assertEqual(args[0], "https://api.example.com/api/scanner/sync")
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer token123")
        self.assertNotIn("token123", args[0])

    @patch("httpx.Client")
    def test_timeout(self, mock_client_class):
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

if __name__ == "__main__":
    unittest.main()
