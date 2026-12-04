"""`EmbedTab._on_stream()` și declanșarea sincronizării Canale-TV.net.

`EmbedTab` e clasa reală; `StreamStore` e real (pe disc temporar). Apelurile `set_found`,
`save_streams`, `notify_stream_changed` și `sync_source` sunt înregistrate într-o listă comună,
ca să se poată verifica ORDINEA lor.
"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("TVTESTER_HOME", tempfile.mkdtemp(prefix="tvtester-test-"))

from tvtester.catalog.store import StreamStore  # noqa: E402
from tvtester.models import Channel, Event, Kind  # noqa: E402
from tvtester.ui.tabs.embed import EmbedTab  # noqa: E402

REFERER = "https://canale-tv.net/"


class EmbedSyncTestCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.order: list[str] = []
        self.sync_snapshots: list[str] = []

        self.app = mock.Mock()
        self.store = StreamStore(Path(tmp.name) / "streams.json", seed_path=Path(tmp.name) / "none.json")
        real_set_found = self.store.set_found

        def set_found(*args, **kwargs):
            self.order.append("set_found")
            return real_set_found(*args, **kwargs)

        self.store.set_found = set_found
        self.app.streams = self.store
        self.app.save_streams.side_effect = lambda: self.order.append("save_streams")
        self.app.notify_stream_changed.side_effect = lambda key, *a: self.order.append("notify_stream_changed")

        def sync_source(key):
            self.order.append(f"sync_source:{key}")
            self.sync_snapshots.append(self.store.url_for("ch1"))   # datele trebuiau deja salvate

        self.app.central_sync.sync_source.side_effect = sync_source

        self.tab = EmbedTab(self.app)             # __init__ real
        self.tab.active_channel = Channel(name="Ch 1", url="https://canale-tv.net/ch1", key="ch1")

    @staticmethod
    def data(url: str, referer: str = REFERER) -> dict:
        return {"url": url, "referer": referer, "activity": "embed"}


class TestOnStream(EmbedSyncTestCase):

    def test_valid_https_url_runs_calls_in_required_order(self):
        url = "https://cdn.example/ch1.m3u8"
        self.tab._on_stream(self.data(url))

        self.assertEqual(self.order,
                         ["set_found", "save_streams", "notify_stream_changed", "sync_source:canale_tv_net"])
        self.app.central_sync.sync_source.assert_called_once_with("canale_tv_net")
        self.app.notify_stream_changed.assert_called_once_with("ch1")
        self.assertEqual(self.sync_snapshots, [url], "sincronizarea vede streamul deja salvat")
        self.assertEqual(self.store.get("ch1").referer, REFERER)
        self.assertEqual(self.tab.active_channel.stream_url, url)
        self.app.set_status.assert_called_once()

    def test_valid_http_url_syncs(self):
        self.tab._on_stream(self.data("http://cdn.example/ch1.m3u8"))
        self.assertEqual(self.order[-1], "sync_source:canale_tv_net")
        self.assertEqual(self.store.url_for("ch1"), "http://cdn.example/ch1.m3u8")

    def test_invalid_url_does_not_sync_or_store(self):
        for bad in ("ftp://cdn.example/x", "blob:https://canale-tv.net/abc", "javascript:alert(1)", "not a url"):
            with self.subTest(url=bad):
                self.order.clear()
                self.tab._on_stream(self.data(bad))
                self.assertEqual(self.order, [])
                self.app.central_sync.sync_source.assert_not_called()
        self.assertIsNone(self.store.get("ch1"))
        self.assertEqual(len(self.tab.streams), 4, "traficul rămâne înregistrat în tab")

    def test_no_active_channel_does_not_sync(self):
        self.tab.active_channel = None
        self.tab._on_stream(self.data("https://cdn.example/ch1.m3u8"))

        self.assertEqual(self.order, [])
        self.app.central_sync.sync_source.assert_not_called()
        self.assertEqual(len(self.tab.streams), 1)

    def test_empty_url_does_not_sync(self):
        self.tab._on_stream(self.data(""))
        self.assertEqual(self.order, [])

    def test_uncatalogued_channel_without_key_does_not_sync(self):
        self.tab.active_channel = Channel(name="Fără cheie", url="https://canale-tv.net/x", key="")
        self.tab._on_stream(self.data("https://cdn.example/x.m3u8"))
        self.assertEqual(self.order, [])

    def test_app_without_central_sync_still_stores_stream(self):
        del self.app.central_sync
        self.tab._on_stream(self.data("https://cdn.example/ch1.m3u8"))
        self.assertEqual(self.order, ["set_found", "save_streams", "notify_stream_changed"])


class TestHandleEventRouting(EmbedSyncTestCase):

    def test_embed_activity_reaches_on_stream_and_syncs(self):
        consumed = self.tab.handle_event(Event(Kind.STREAM, "x", self.data("https://cdn.example/ch1.m3u8")))
        self.assertFalse(consumed, "evenimentul rămâne și în log")
        self.app.central_sync.sync_source.assert_called_once_with("canale_tv_net")

    def test_other_activity_does_not_sync(self):
        data = self.data("https://cdn.example/ch1.m3u8")
        data["activity"] = "tvtun"
        self.tab.handle_event(Event(Kind.STREAM, "x", data))
        self.app.central_sync.sync_source.assert_not_called()


if __name__ == "__main__":
    unittest.main()
