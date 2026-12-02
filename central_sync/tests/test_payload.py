import unittest
import json
from datetime import datetime, timezone, timedelta
from central_sync.payload import PayloadBuilder
from tvtester.catalog.entries import CatalogEntry, StreamRecord, ST_OK

class TestPayloadBuilder(unittest.TestCase):
    def setUp(self):
        self.builder = PayloadBuilder(scan_id="test-scan-123")
        self.entry = CatalogEntry(key="ch1", source_label="S1", label="Channel 1")
        self.stream = StreamRecord(url="http://stream", status=ST_OK)

    def test_scan_id_auto_generation(self):
        builder = PayloadBuilder()
        self.assertTrue(len(builder.scan_id) > 0)
        self.assertIsInstance(builder.scan_id, str)
        
        # Stabilitate între apeluri
        builder.set_source("k", "n", "t")
        builder.set_timing(datetime.now(timezone.utc), datetime.now(timezone.utc))
        first_id = builder.scan_id
        payload = builder.build_dict()
        self.assertEqual(payload["scan_id"], first_id)

    def test_scan_id_explicit(self):
        self.assertEqual(self.builder.scan_id, "test-scan-123")

    def test_scanner_version(self):
        payload = self._build_valid_minimal()
        self.assertEqual(payload["scanner_version"], "2.2.0")

    def test_timing_utc(self):
        start = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
        end = datetime(2026, 12, 1, 11, 0, tzinfo=timezone.utc)
        self.builder.set_timing(start, end)
        payload = self._build_valid_minimal()
        self.assertEqual(payload["started_at"], "2026-12-01T10:00:00Z")
        self.assertEqual(payload["finished_at"], "2026-12-01T11:00:00Z")

    def test_timing_offset(self):
        # +02:00
        tz = timezone(timedelta(hours=2))
        start = datetime(2026, 12, 1, 12, 0, tzinfo=tz) # 10:00 UTC
        end = datetime(2026, 12, 1, 13, 0, tzinfo=tz)   # 11:00 UTC
        self.builder.set_timing(start, end)
        payload = self._build_valid_minimal()
        self.assertEqual(payload["started_at"], "2026-12-01T10:00:00Z")
        self.assertEqual(payload["finished_at"], "2026-12-01T11:00:00Z")

    def test_timing_naive_rejected(self):
        with self.assertRaises(ValueError):
            self.builder.set_timing(datetime.now(), datetime.now())

    def test_timing_order_invalid(self):
        start = datetime(2026, 12, 1, 11, 0, tzinfo=timezone.utc)
        end = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
        with self.assertRaises(ValueError):
            self.builder.set_timing(start, end)

    def test_source_invalid(self):
        with self.assertRaises(ValueError):
            self.builder.set_source("", "", "")

    def test_channel_and_stream_valid(self):
        self.builder.add_channel(self.entry, [self.stream])
        payload = self._build_valid_minimal()
        self.assertEqual(len(payload["channels"]), 1)
        ch = payload["channels"][0]
        self.assertEqual(ch["source_channel_key"], "ch1")
        self.assertNotIn("source_channel_id", ch)
        self.assertEqual(ch["streams"][0]["url"], "http://stream")

    def test_scan_id_blank_rejected(self):
        with self.assertRaises(ValueError):
            PayloadBuilder(scan_id="   ")

    def test_stream_url_blank_rejected(self):
        with self.assertRaises(ValueError):
            self.builder.add_channel(self.entry, [StreamRecord(url="   ")])

    def test_source_invalid_input_types(self):
        with self.assertRaises(TypeError):
            self.builder.set_source(123, "name", "type")
        with self.assertRaises(TypeError):
            self.builder.set_source("key", ["name"], "type")
        with self.assertRaises(TypeError):
            self.builder.set_source("key", "name", {"type": "t"})

    def test_build_invalid_source(self):
        # Setează date parțial invalide direct prin modificare (cum ar fi None)
        self.builder.set_source("k", "n", "t")
        self.builder.set_timing(datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc), 
                                datetime(2026, 12, 1, 11, 0, tzinfo=timezone.utc))
        self.builder.source["type"] = "" # Invalid
        with self.assertRaises(ValueError):
            self.builder.build_dict()

    def test_add_channel_invalid_stream_list(self):
        with self.assertRaises(TypeError):
            self.builder.add_channel(self.entry, [self.stream, "invalid_stream_object"])
        # Verificăm că lista canalelor a rămas goală
        self.assertEqual(len(self.builder.channels), 0)

    def test_optional_fields_absent(self):
        stream = StreamRecord(url="http://s") # referer implicit ""
        self.builder.add_channel(self.entry, [stream])
        payload = self._build_valid_minimal()
        self.assertEqual(payload["channels"][0]["streams"][0]["referer"], "")

    def test_json_serialization(self):
        payload_dict = self._build_valid_minimal()
        payload_json = json.dumps(payload_dict)
        self.assertIn('"scan_id": "test-scan-123"', payload_json)

    def test_invalid_channel(self):
        with self.assertRaises(ValueError):
            self.builder.add_channel(CatalogEntry(key="", source_label="", label=""), [])
        with self.assertRaises(ValueError):
            self.builder.add_channel(CatalogEntry(key="ch1", source_label="", label=" "), [])

    def test_invalid_channel_types(self):
        with self.assertRaises(TypeError):
            self.builder.add_channel(CatalogEntry(key=123, source_label="a", label="a"), [])
        with self.assertRaises(TypeError):
            self.builder.add_channel(CatalogEntry(key="ch1", source_label="a", label=None), [])

    def test_invalid_stream(self):
        with self.assertRaises(ValueError):
            self.builder.add_channel(self.entry, [StreamRecord(url="")])
        with self.assertRaises(ValueError):
            self.builder.add_channel(self.entry, [StreamRecord(url="  ")])

    def test_invalid_stream_url_type(self):
        with self.assertRaises(TypeError):
            self.builder.add_channel(self.entry, [StreamRecord(url=None)])

    def test_scan_id_readonly(self):
        with self.assertRaises(AttributeError):
            self.builder.scan_id = "new-id"

    def test_add_channel_integrity(self):
        # Confirmă că eroarea nu lasă un canal parțial
        initial_count = len(self.builder.channels)
        with self.assertRaises(TypeError):
            self.builder.add_channel(self.entry, [self.stream, "not-a-stream"])
        self.assertEqual(len(self.builder.channels), initial_count)

    def test_type_validation(self):
        with self.assertRaises(TypeError):
            PayloadBuilder(scan_id=123)
        with self.assertRaises(TypeError):
            self.builder.add_channel("not an entry", [])

    def _build_valid_minimal(self):
        if not self.builder.source["key"]:
            self.builder.set_source("k", "n", "t")
        if not self.builder.started_at:
            self.builder.set_timing(
                datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc),
                datetime(2026, 12, 1, 11, 0, tzinfo=timezone.utc)
            )
        return self.builder.build_dict()

if __name__ == '__main__':
    unittest.main()
