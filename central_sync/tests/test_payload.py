import unittest
import json
import re
from datetime import datetime, timezone, timedelta
from central_sync.payload import PayloadBuilder
from tvtester.catalog.entries import CatalogEntry, StreamRecord, ST_OK


class ReplicatedPayloadValidator:
    """Replică exact regulile din src/Security/PayloadValidator.php (PHP) pentru
    timestampurile și URL-urile de stream — folosit ca linie de adevăr locală în test,
    pentru a demonstra că un StreamRecord cu câmpuri goale produce un payload valid.
    """

    ALLOWED_STREAM_STATUSES = ("unknown", "ok", "dead", "decoy", "blocked", "error")
    _TS_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(Z|([\+\-])(\d{2}):(\d{2}))$")

    @classmethod
    def is_valid_timestamp(cls, value) -> bool:
        """Oglindă strictă a PayloadValidator::isValidTimestamp (ISO 8601 cu fus orar obligatoriu)."""
        if not isinstance(value, str) or value == "":
            return False
        m = cls._TS_RE.match(value)
        if not m:
            return False
        hour, minute, second = int(m.group(4)), int(m.group(5)), int(m.group(6))
        if hour > 23 or minute > 59 or second > 59:
            return False
        # Verificăm data calendaristică (echivalent checkdate din PHP).
        try:
            datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return False
        return True

    @classmethod
    def validate_stream_fields(cls, stream: dict):
        """Verifică câmpurile opționale de stream după regulile PHP; întoarce listă de erori."""
        errors = []
        for field in ("found_at", "last_check", "last_ok", "valid_until"):
            if field in stream and stream[field] is not None:
                if not isinstance(stream[field], str):
                    errors.append(f"{field} trebuie să fie string sau null.")
                elif not cls.is_valid_timestamp(stream[field]):
                    errors.append(f"{field} timestamp invalid.")
        if "referer" in stream and stream["referer"] is not None:
            if not isinstance(stream["referer"], str):
                errors.append("referer trebuie să fie string sau null.")
        if "detail" in stream and stream["detail"] is not None:
            if not isinstance(stream["detail"], str):
                errors.append("detail trebuie să fie string sau null.")
        if "status" in stream:
            if not isinstance(stream["status"], str) or stream["status"] not in cls.ALLOWED_STREAM_STATUSES:
                errors.append("status invalid.")
        return errors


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
        self.assertEqual(ch["source_channel_id"], self.entry.source_channel_id)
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
        stream = StreamRecord(url="http://s") # referer implicit "" -> None in payload
        self.builder.add_channel(self.entry, [stream])
        payload = self._build_valid_minimal()
        self.assertIsNone(payload["channels"][0]["streams"][0]["referer"])

    def test_json_serialization(self):
        payload_dict = self._build_valid_minimal()
        payload_json = json.dumps(payload_dict)
        self.assertIn('"scan_id": "test-scan-123"', payload_json)

    def test_invalid_channel_key_blank(self):
        with self.assertRaises(ValueError):
            self.builder.add_channel(CatalogEntry(key="   ", source_label="S", label="L"), [])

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

    def test_blank_stream_fields_pass_real_payload_validator(self):
        """Prove: a StreamRecord with empty-string referer/detail/found_at/last_check/last_ok
        produces a payload that passes PayloadValidator (no 400 for empty timestamps)."""
        self.builder.set_source("k", "n", "t")
        self.builder.set_timing(
            datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc),
            datetime(2026, 12, 1, 11, 0, tzinfo=timezone.utc),
        )
        blank_stream = StreamRecord(
            url="http://stream",
            referer="",
            status=ST_OK,
            detail="",
            found_at="",
            last_check="",
            last_ok="",
        )
        self.builder.add_channel(self.entry, [blank_stream])
        payload = self.builder.build_dict()
        stream = payload["channels"][0]["streams"][0]

        # All blank strings must have become None in the payload.
        self.assertIsNone(stream["referer"])
        self.assertIsNone(stream["detail"])
        self.assertIsNone(stream["found_at"])
        self.assertIsNone(stream["last_check"])
        self.assertIsNone(stream["last_ok"])

        # Now prove it passes the real PayloadValidator rules (replicated).
        errors = ReplicatedPayloadValidator.validate_stream_fields(stream)
        self.assertEqual(errors, [], f"Stream with blank fields should pass validator, got: {errors}")

    def test_valid_timestamp_string_passes(self):
        self.builder.set_source("k", "n", "t")
        self.builder.set_timing(
            datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc),
            datetime(2026, 12, 1, 11, 0, tzinfo=timezone.utc),
        )
        good_stream = StreamRecord(
            url="http://stream",
            referer="https://ref.example/",
            status=ST_OK,
            detail="ok",
            found_at="2026-12-01T10:00:00Z",
            last_check="2026-12-01T10:30:00Z",
            last_ok="2026-12-01T10:30:00Z",
        )
        self.builder.add_channel(self.entry, [good_stream])
        payload = self.builder.build_dict()
        stream = payload["channels"][0]["streams"][0]
        errors = ReplicatedPayloadValidator.validate_stream_fields(stream)
        self.assertEqual(errors, [], f"Valid stream should pass, got: {errors}")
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
