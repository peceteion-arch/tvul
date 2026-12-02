import unittest
import json
import uuid
from datetime import datetime, timezone
from tvtester.catalog.entries import CatalogEntry, StreamRecord, ST_OK
from central_sync.payload import PayloadBuilder

class TestPayloadBuilder(unittest.TestCase):
    def setUp(self):
        self.scan_id = "test-scan-123"
        self.builder = PayloadBuilder(scan_id=self.scan_id)
        
        # Mock CatalogEntry
        self.entry = CatalogEntry(
            key="chan_1",
            source_label="Source 1",
            label="Channel One",
            tvg_id="tvg_1",
            tvg_name="TVG One",
            group="News",
            embed_url="https://example.com/embed/chan_1"
        )
        
        # Mock StreamRecord
        self.stream = StreamRecord(
            url="http://stream.url",
            referer="http://referer.com",
            status=ST_OK,
            detail="Working fine",
            found_at="2026-12-01T10:00:00Z",
            last_check="2026-12-01T10:05:00Z",
            last_ok="2026-12-01T10:05:00Z"
        )

    def test_valid_payload_dict(self):
        self.builder.set_source("key1", "Source Name", "Type")
        start = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
        end = datetime(2026, 12, 1, 11, 0, tzinfo=timezone.utc)
        self.builder.set_timing(start, end)
        
        self.builder.add_channel(self.entry, [self.stream])
        
        payload_dict = self.builder.build_dict()
        
        self.assertEqual(payload_dict["scan_id"], self.scan_id)
        self.assertEqual(payload_dict["schema_version"], 1)
        self.assertEqual(payload_dict["channels"][0]["source_channel_id"], "chan_1")
        self.assertEqual(payload_dict["channels"][0]["name"], "Channel One")
        self.assertEqual(payload_dict["channels"][0]["streams"][0]["url"], "http://stream.url")
        self.assertEqual(payload_dict["channels"][0]["streams"][0]["status"], ST_OK)
        
        # ISO 8601 with Z
        self.assertEqual(payload_dict["started_at"], "2026-12-01T10:00:00Z")
        self.assertEqual(payload_dict["finished_at"], "2026-12-01T11:00:00Z")

    def test_multiple_channels_and_streams(self):
        self.builder.set_source("src", "Name", "Type")
        self.builder.set_timing(datetime.now(timezone.utc), datetime.now(timezone.utc))
        
        entry2 = CatalogEntry(key="chan_2", source_label="S2", label="Two")
        stream2 = StreamRecord(url="http://s2.url")
        
        self.builder.add_channel(self.entry, [self.stream])
        self.builder.add_channel(entry2, [stream2])
        
        payload_dict = self.builder.build_dict()
        self.assertEqual(len(payload_dict["channels"]), 2)
        self.assertEqual(payload_dict["channels"][1]["name"], "Two")
        self.assertEqual(len(payload_dict["channels"][1]["streams"]), 1)

    def test_invalid_entry_raises_error(self):
        # Entry without key/label
        bad_entry = CatalogEntry(key="", source_label="", label="")
        with self.assertRaises(ValueError):
            self.builder.add_channel(bad_entry, [self.stream])

    def test_incomplete_timing_raises_error(self):
        self.builder.set_source("s", "n", "t")
        # No timing set
        with self.assertRaises(ValueError):
            self.builder.build_dict()

    def test_json_serialization(self):
        self.builder.set_source("s", "n", "t")
        self.builder.set_timing(datetime(2026,1,1,tzinfo=timezone.utc), datetime(2026,1,1,tzinfo=timezone.utc))
        self.builder.add_channel(self.entry, [self.stream])
        
        payload_dict = self.builder.build_dict()
        payload_json = json.dumps(payload_dict)
        self.assertIsInstance(payload_json, str)
        
        reloaded = json.loads(payload_json)
        self.assertEqual(reloaded["scan_id"], self.scan_id)

if __name__ == '__main__':
    unittest.main()
