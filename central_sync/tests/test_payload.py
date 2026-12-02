import unittest
from datetime import datetime
from central_sync.payload import PayloadBuilder
import json

class TestPayloadBuilder(unittest.TestCase):
    def setUp(self):
        self.builder = PayloadBuilder(scan_id="test-scan-123")

    def test_basic_payload(self):
        self.builder.set_source("key1", "Source Name", "Type")
        self.builder.set_timing(datetime(2026, 12, 1, 10, 0), datetime(2026, 12, 1, 11, 0))
        
        payload_str = self.builder.build()
        data = json.loads(payload_str)
        
        self.assertEqual(data["scan_id"], "test-scan-123")
        self.assertEqual(data["schema_version"], 1)
        self.assertEqual(data["source"]["name"], "Source Name")
        self.assertEqual(data["started_at"], "2026-12-01T10:00:00")

    def test_channels_and_streams(self):
        self.builder.add_channel("Pro TV", "protv.ro", "Pro TV", [{"url": "http://stream1"}])
        payload_str = self.builder.build()
        data = json.loads(payload_str)
        
        self.assertEqual(len(data["channels"]), 1)
        self.assertEqual(data["channels"][0]["name"], "Pro TV")
        self.assertEqual(data["channels"][0]["streams"][0]["url"], "http://stream1")

    def test_optional_fields_absent(self):
        # Timing not set
        payload_str = self.builder.build()
        data = json.loads(payload_str)
        self.assertIsNone(data["started_at"])

if __name__ == '__main__':
    unittest.main()
