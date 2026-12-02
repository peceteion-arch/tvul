import unittest
from datetime import datetime, timezone
from unittest.mock import MagicMock
from tvtester.catalog.entries import CatalogEntry, StreamRecord
from tvtester.catalog.store import Catalog, StreamStore
from tvtester.catalog.tvtun_store import TvTunStore, TvTunEntry, MODE_LIVE, MODE_VOD
from central_sync.sources.base import BaseSourceAdapter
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

    def test_live_invalid_url_excluded(self):
        entry = TvTunEntry(key="live1", url="https://tvtun.com/ch1", name="LiveCh", mode=MODE_LIVE, live_url="ftp://bad.com")
        self.store.entries.append(entry)

        channels = self.adapter.collect_channels()
        self.assertEqual(len(channels), 0)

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
        self.assertEqual(sr_list[0].found_at, "scan-time")
        self.assertEqual(sr_list[0].last_check, "check-time")
        self.assertEqual(sr_list[0].last_ok, "ok-time")


if __name__ == "__main__":
    unittest.main()