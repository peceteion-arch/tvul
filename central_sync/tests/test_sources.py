import unittest
import copy
import json
import tempfile
from dataclasses import fields
from datetime import datetime, timezone, timedelta
from pathlib import Path
from unittest.mock import MagicMock
from tvtester.catalog.entries import CatalogEntry, StreamRecord
from tvtester.catalog.store import Catalog, StreamStore
from tvtester.catalog.tvtun_store import TvTunStore, TvTunEntry, TvTunItem, MODE_LIVE, MODE_VOD
from central_sync.sources.base import BaseSourceAdapter, is_valid_http_url
from central_sync.sources.registry import SourceRegistry
from central_sync.sources.canale_tv_net import CanaleTvNetAdapter
from central_sync.sources.tvtun import TvtunAdapter


class TestSourceRegistry(unittest.TestCase):
    def setUp(self):
        self.registry = SourceRegistry()

    def test_register_adapters(self):
        catalog = Catalog()
        stream_store = StreamStore()
        adapter = CanaleTvNetAdapter(catalog, stream_store)

        self.registry.register(adapter)
        self.assertEqual(len(self.registry), 1)

    def test_register_multiple_adapters(self):
        catalog = Catalog()
        stream_store = StreamStore()
        tvtun_store = TvTunStore()

        adapter1 = CanaleTvNetAdapter(catalog, stream_store)
        adapter2 = TvtunAdapter(tvtun_store)

        self.registry.register(adapter1)
        self.registry.register(adapter2)

        self.assertEqual(len(self.registry), 2)
        self.assertIn(adapter1, self.registry.list_adapters())
        self.assertIn(adapter2, self.registry.list_adapters())

    def test_source_key_with_spaces_rejected(self):
        class PaddedKeyAdapter(BaseSourceAdapter):
            @property
            def source_key(self): return " canale_tv_net "
            @property
            def source_name(self): return "Padded"
            @property
            def source_type(self): return "website"
            def collect_channels(self): return []

        with self.assertRaises(ValueError):
            self.registry.register(PaddedKeyAdapter())

        class TrailingSpaceAdapter(BaseSourceAdapter):
            @property
            def source_key(self): return "canale_tv_net "
            @property
            def source_name(self): return "Trailing"
            @property
            def source_type(self): return "website"
            def collect_channels(self): return []

        with self.assertRaises(ValueError):
            self.registry.register(TrailingSpaceAdapter())

    def test_duplicate_key_rejected(self):
        catalog = Catalog()
        stream_store = StreamStore()
        adapter = CanaleTvNetAdapter(catalog, stream_store)
        self.registry.register(adapter)
        with self.assertRaises(ValueError):
            self.registry.register(adapter)

    def test_invalid_adapter_rejected(self):
        with self.assertRaises(TypeError):
            self.registry.register(MagicMock(spec=["source_key"]))

    def test_source_key_blank_rejected(self):
        class BadAdapter(BaseSourceAdapter):
            @property
            def source_key(self): return "  "
            @property
            def source_name(self): return "Bad"
            @property
            def source_type(self): return "website"
            def collect_channels(self): return []
            
        with self.assertRaises(ValueError):
            self.registry.register(BadAdapter())

    def test_invalid_metadata_types_rejected(self):
        class BadKeyAdapter(BaseSourceAdapter):
            @property
            def source_key(self): return 123
            @property
            def source_name(self): return "Bad"
            @property
            def source_type(self): return "website"
            def collect_channels(self): return []
            
        with self.assertRaises(ValueError):
            self.registry.register(BadKeyAdapter())
        
        class BadNameAdapter(BaseSourceAdapter):
            @property
            def source_key(self): return "valid"
            @property
            def source_name(self): return None
            @property
            def source_type(self): return "website"
            def collect_channels(self): return []
            
        with self.assertRaises(ValueError):
            self.registry.register(BadNameAdapter())

    def test_new_source_registration(self):
        class CustomAdapter(BaseSourceAdapter):
            @property
            def source_key(self): return "custom"
            @property
            def source_name(self): return "Custom"
            @property
            def source_type(self): return "api"
            def collect_channels(self): return []

        self.registry.register(CustomAdapter())
        self.assertEqual(len(self.registry), 1)


class TestCanaleTvNetAdapter(unittest.TestCase):
    def setUp(self):
        self.catalog = Catalog()
        self.stream_store = StreamStore()
        self.adapter = CanaleTvNetAdapter(self.catalog, self.stream_store)

    def test_adapter_metadata(self):
        self.assertEqual(self.adapter.source_key, "canale_tv_net")
        self.assertEqual(self.adapter.source_name, "Canale-TV.net")
        self.assertEqual(self.adapter.source_type, "website")

    def test_valid_embed_url_included(self):
        entry = CatalogEntry(key="ch1", source_label="S1", label="L1", embed_url="https://example.com/ch1")
        self.catalog.add(entry)

        channels = self.adapter.collect_channels()
        self.assertEqual(len(channels), 1)
        self.assertEqual(channels[0][0].key, "ch1")

    def test_invalid_embed_url_excluded(self):
        entry1 = CatalogEntry(key="ch1", source_label="S1", label="L1", embed_url="ftp://example.com/ch1")
        entry2 = CatalogEntry(key="ch2", source_label="S2", label="L2", embed_url="")
        self.catalog.add(entry1)
        self.catalog.add(entry2)

        channels = self.adapter.collect_channels()
        self.assertEqual(len(channels), 0)

    def test_stream_preserved(self):
        entry = CatalogEntry(key="ch1", source_label="S1", label="L1", embed_url="https://example.com")
        self.catalog.add(entry)
        self.stream_store.set_found("ch1", "https://stream.com", "https://referer.com")

        channels = self.adapter.collect_channels()
        self.assertEqual(len(channels), 1)
        self.assertEqual(channels[0][1][0].url, "https://stream.com")
        self.assertEqual(channels[0][1][0].referer, "https://referer.com")

    def test_no_stream_empty_list(self):
        entry = CatalogEntry(key="ch1", source_label="S1", label="L1", embed_url="https://example.com")
        self.catalog.add(entry)

        channels = self.adapter.collect_channels()
        self.assertEqual(len(channels), 1)
        self.assertEqual(channels[0][1], [])

    def test_disabled_included(self):
        entry = CatalogEntry(key="ch1", source_label="S1", label="L1", embed_url="https://example.com", enabled=False)
        self.catalog.add(entry)

        channels = self.adapter.collect_channels()
        self.assertEqual(len(channels), 1)


class TestTvtunAdapter(unittest.TestCase):
    def setUp(self):
        self.store = TvTunStore()
        self.adapter = TvtunAdapter(self.store)

    def test_adapter_metadata(self):
        self.assertEqual(self.adapter.source_key, "tvtun")
        self.assertEqual(self.adapter.source_name, "TvTun")
        self.assertEqual(self.adapter.source_type, "website")

    def test_live_included(self):
        entry = TvTunEntry(key="live1", url="https://tvtun.com/ch1", name="LiveCh", mode=MODE_LIVE, live_url="https://stream.com")
        self.store.entries.append(entry)

        channels = self.adapter.collect_channels()
        self.assertEqual(len(channels), 1)
        self.assertEqual(channels[0][0].key, "live1")

    def test_vod_excluded(self):
        entry = TvTunEntry(key="vod1", url="https://tvtun.com/ch1", name="VodCh", mode=MODE_VOD, live_url="https://stream.com")
        self.store.entries.append(entry)

        channels = self.adapter.collect_channels()
        self.assertEqual(len(channels), 0)

    def test_live_invalid_url_included_with_empty_streams(self):
        # Pas 3: LIVE fără live_url valid → se include în payload cu streams=[] (nu se exclude).
        entry = TvTunEntry(key="live1", url="https://tvtun.com/ch1", name="LiveCh", mode=MODE_LIVE, live_url="ftp://bad.com")
        self.store.entries.append(entry)

        channels = self.adapter.collect_channels()
        self.assertEqual(len(channels), 1)
        self.assertEqual(channels[0][0].key, "live1")
        self.assertEqual(channels[0][1], [])   # streams gol, nu excludere

    def test_live_url_none_included_with_empty_streams(self):
        # live_url gol (None/empty) → canalul rămâne în payload, streams=[]
        entry = TvTunEntry(key="live2", url="https://tvtun.com/ch2", name="LiveCh", mode=MODE_LIVE, live_url="")
        self.store.entries.append(entry)

        channels = self.adapter.collect_channels()
        self.assertEqual(len(channels), 1)
        self.assertEqual(channels[0][1], [])

    def test_key_stable_after_dedupe_on_load(self):
        """Verifică: cheia persistă în JSON după prima generare, iar _dedupe la load nu rescrie niciodată
        o cheie existentă (doar cheile noi pot primi sufix)."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "tvtun.json"

        # Faza 1: store gol, adăugăm două URL-uri cu același slug → prima ia cheia, a doua sufix -2
        store = TvTunStore(path)
        e1 = store.add("https://tvtun.com/canal/?url=slug-a")
        e2 = store.add("https://tvtun.com/alt/?url=slug-a")
        self.assertIsNotNone(e1)
        self.assertIsNotNone(e2)
        self.assertEqual(e1.key, "slug-a")
        self.assertEqual(e2.key, "slug-a-2")
        store.save()

        # Cheile persistă în JSON
        raw = json.loads(path.read_text(encoding="utf-8"))
        keys_in_json = [ch["key"] for ch in raw["channels"]]
        self.assertIn("slug-a", keys_in_json)
        self.assertIn("slug-a-2", keys_in_json)

        # Faza 2: reload din fișier — cheile existente rămân neschimbate
        store2 = TvTunStore(path)
        store2.load()
        keys_after_reload = [e.key for e in store2.entries]
        self.assertEqual(keys_after_reload, ["slug-a", "slug-a-2"])

        # Faza 3: adăugăm o a treia intrare cu același slug la store2
        e3 = store2.add("https://tvtun.com/alt-2/?url=slug-a")
        self.assertIsNotNone(e3)
        self.assertEqual(e3.key, "slug-a-3")   # doar cheile NOU primesc sufix
        store2.save()

        # Faza 4: încă un reload — toate trei persistă
        store3 = TvTunStore(path)
        store3.load()
        self.assertEqual([e.key for e in store3.entries], ["slug-a", "slug-a-2", "slug-a-3"])

    def test_field_mapping(self):
        entry = TvTunEntry(key="live1", url="https://tvtun.com/ch1", name="LiveCh", mode=MODE_LIVE, live_url="https://stream.com", live_referer="https://ref.com", status="ok", detail="det", last_scan="scan-time", last_check="check-time", last_ok="ok-time")
        self.store.entries.append(entry)

        channels = self.adapter.collect_channels()
        self.assertEqual(len(channels), 1)
        ce, sr_list = channels[0]
        self.assertEqual(ce.key, "live1")
        self.assertEqual(ce.embed_url, "https://tvtun.com/ch1")
        self.assertEqual(sr_list[0].url, "https://stream.com")
        self.assertEqual(sr_list[0].referer, "https://ref.com")
        self.assertEqual(sr_list[0].status, "ok")
        self.assertEqual(sr_list[0].detail, "det")
        self.assertEqual(sr_list[0].found_at, "scan-time")
        self.assertEqual(sr_list[0].last_check, "check-time")
        self.assertEqual(sr_list[0].last_ok, "ok-time")

    def test_status_and_detail_mapping(self):
        entry = TvTunEntry(key="live2", url="https://tvtun.com/ch2", name="Live2", mode=MODE_LIVE, live_url="https://s.com", live_referer="https://r.com", status="dead", detail="Connection refused", last_scan="ts", last_check="lc", last_ok="lo")
        self.store.entries.append(entry)

        channels = self.adapter.collect_channels()
        self.assertEqual(channels[0][1][0].status, "dead")
        self.assertEqual(channels[0][1][0].detail, "Connection refused")

    def test_tvtun_original_not_modified(self):
        # Două obiecte TvTunItem distincte, cu valori distincte pentru toate câmpurile principale
        item1 = TvTunItem(prog_id="p1", title="First Item", stream_url="https://stream1.com", referer="https://ref1.com")
        item2 = TvTunItem(prog_id="p2", title="Second Item", stream_url="https://stream2.com", referer="https://ref2.com")
        
        entry = TvTunEntry(
            key="live1",
            url="https://tvtun.com",
            name="L",
            mode=MODE_LIVE,
            live_url="https://s.com",
            live_referer="https://r.com",
            status="ok",
            detail="det",
            last_scan="scan",
            last_check="check",
            last_ok="ok",
            enabled=False,
            recheck_min=5,
            items=[item1, item2],
            # Completeaza si campurile omitate anterior pentru o verificare exhaustiva
            resolve_first=2,
            now_title="Now Title",
            now_time="Now Time",
            last_error="err",
            next_check="next",
            refresh_due="due",
            attempts=1,
            giveups=2,
            errors=3
        )

        # Salveaza o copie independenta a starii complete (toate campurile dataclass, incluzand items)
        original_state = {f.name: copy.deepcopy(getattr(entry, f.name)) for f in fields(entry)}

        self.store.entries.append(entry)
        self.adapter.collect_channels()

        now = datetime.now(timezone.utc)
        self.adapter.build_payload(now - timedelta(hours=1), now)

        # Verifică automat că fiecare camp al dataclass-ului a ramas neschimbat
        # (inclusiv lista `items` cu toate obiectele din ea)
        for f in fields(entry):
            self.assertEqual(entry.__getattribute__(f.name), original_state[f.name], f"Campul {f.name} a fost modificat")

class TestIsValidHttpUrl(unittest.TestCase):
    def test_valid_url(self):
        self.assertTrue(is_valid_http_url("https://example.com"))
        self.assertTrue(is_valid_http_url("http://example.com"))

    def test_invalid_schemes(self):
        self.assertFalse(is_valid_http_url("ftp://example.com"))
        self.assertFalse(is_valid_http_url("file://example.com"))

    def test_invalid_port(self):
        self.assertFalse(is_valid_http_url("https://example.com:99999"))
        self.assertFalse(is_valid_http_url("https://example.com:0"))
        self.assertFalse(is_valid_http_url("https://example.com:-1"))
        self.assertTrue(is_valid_http_url("https://example.com:443"))
        self.assertTrue(is_valid_http_url("https://example.com:8080"))

    def test_malformed_url(self):
        self.assertFalse(is_valid_http_url("https://example.com:notaport"))

    def test_invalid_input_type(self):
        self.assertFalse(is_valid_http_url(123))
        self.assertFalse(is_valid_http_url(None))


class TestPayloadBuilding(unittest.TestCase):
    def setUp(self):
        self.now = datetime.now(timezone.utc)
        self.start = self.now - timedelta(hours=1)

    def test_payload_building_canale_tv_net(self):
        catalog = Catalog()
        stream_store = StreamStore()
        entry = CatalogEntry(key="ch1", source_label="S1", label="L1", embed_url="https://example.com")
        catalog.add(entry)
        stream_store.set_found("ch1", "https://stream.com", "https://ref.com")

        adapter = CanaleTvNetAdapter(catalog, stream_store)
        payload = adapter.build_payload(self.start, self.now)

        self.assertEqual(payload["source"]["key"], "canale_tv_net")
        self.assertEqual(len(payload["channels"]), 1)
        self.assertEqual(payload["channels"][0]["source_channel_key"], "ch1")

    def test_payload_building_tvtun(self):
        tvtun_store = TvTunStore()
        entry = TvTunEntry(key="live1", url="https://tvtun.com/ch1", name="LiveCh", mode=MODE_LIVE, live_url="https://stream.com")
        tvtun_store.entries.append(entry)

        adapter = TvtunAdapter(tvtun_store)
        payload = adapter.build_payload(self.start, self.now)

        self.assertEqual(payload["source"]["key"], "tvtun")
        self.assertEqual(len(payload["channels"]), 1)
        self.assertEqual(payload["channels"][0]["source_channel_key"], "live1")

    def test_payloads_independent(self):
        catalog = Catalog()
        stream_store = StreamStore()
        catalog.add(CatalogEntry(key="c1", source_label="S", label="L", embed_url="https://x.com"))
        
        tvtun_store = TvTunStore()
        tvtun_store.entries.append(TvTunEntry(key="t1", url="https://tvtun.com", name="N", mode=MODE_LIVE, live_url="https://s.com"))

        adapter1 = CanaleTvNetAdapter(catalog, stream_store)
        adapter2 = TvtunAdapter(tvtun_store)

        payload1 = adapter1.build_payload(self.start, self.now)
        payload2 = adapter2.build_payload(self.start, self.now)

        self.assertEqual(payload1["source"]["key"], "canale_tv_net")
        self.assertEqual(payload2["source"]["key"], "tvtun")

        self.assertEqual(len(payload1["channels"]), 1)
        self.assertEqual(payload1["channels"][0]["source_channel_key"], "c1")
        self.assertNotIn("t1", [c["source_channel_key"] for c in payload1["channels"]])
        self.assertEqual(len(payload2["channels"]), 1)
        self.assertEqual(payload2["channels"][0]["source_channel_key"], "t1")
        self.assertNotIn("c1", [c["source_channel_key"] for c in payload2["channels"]])

    def test_payload_objects_not_modified(self):
        catalog = Catalog()
        stream_store = StreamStore()
        entry = CatalogEntry(key="ch1", source_label="S1", label="L1", embed_url="https://example.com")
        catalog.add(entry)
        stream_store.set_found("ch1", "https://stream.com", "https://ref.com")

        original_key = entry.key
        original_label = entry.label
        original_stream = stream_store.get("ch1")
        original_url = original_stream.url
        original_referer = original_stream.referer

        adapter = CanaleTvNetAdapter(catalog, stream_store)
        adapter.build_payload(self.start, self.now)

        self.assertEqual(entry.key, original_key)
        self.assertEqual(entry.label, original_label)
        self.assertEqual(stream_store.get("ch1").url, original_url)
        self.assertEqual(stream_store.get("ch1").referer, original_referer)

    def test_vod_items_excluded(self):
        tvtun_store = TvTunStore()
        item = TvTunItem(prog_id="p1", title="Item")
        entry = TvTunEntry(key="t1", url="https://tvtun.com", name="N", mode=MODE_LIVE, live_url="https://s.com", items=[item])
        tvtun_store.entries.append(entry)

        adapter = TvtunAdapter(tvtun_store)
        payload = adapter.build_payload(self.start, self.now)

        channel = payload["channels"][0]
        self.assertNotIn("items", channel)
        self.assertNotIn("vod", channel)


if __name__ == "__main__":
    unittest.main()