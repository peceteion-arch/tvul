"""Reîmprospătare cu Chrome + fallback automat (logica tabului, fără ferestre)."""

import asyncio
import time
from concurrent.futures import Future
from types import SimpleNamespace

from tvtester.catalog.entries import ST_OK, StreamRecord
from tvtester.catalog.store import StreamStore
from tvtester.engine.fallback import FallbackMixin
from tvtester.models import Event, Kind, StreamCandidate
from tvtester.ui.fallback_dialog import FallbackDialog
from tvtester.ui.tabs.playlist import PlaylistTab, _RefreshRun

PAGES = ["http://f1/", "http://f2/", "http://f3/"]


def _done(value):
    future = Future()
    future.set_result(value)
    return future


class _Env:
    def __init__(self, tmp_path, keys=("a",), primary="", fallbacks=PAGES):
        self.store = StreamStore(tmp_path / "streams.json")
        for key in keys:
            self.store.records[key] = StreamRecord(url=f"http://old/{key}.m3u8",
                                                   fallback_urls=list(fallbacks))
        self.primary, self.captures, self.fallback_calls, self.notified = primary, [], [], []
        self.pending = []

        def capture(url, timeout):
            self.captures.append(url)
            return _done({"url": self.primary, "referer": "", "reason": "nimic"})

        def test_fallbacks(key, sources, run_id):
            self.fallback_calls.append((key, sources, run_id))
            self.pending.append(Future())
            return self.pending[-1]

        app = SimpleNamespace(
            catalog=SimpleNamespace(get=lambda k: SimpleNamespace(display_name=k, embed_url=f"http://p/{k}")),
            streams=self.store,
            settings=SimpleNamespace(refresh_timeout_s=30, refresh_parallel=1),
            browser=SimpleNamespace(capture_stream=capture, test_fallbacks=test_fallbacks),
            safe=lambda fn, *a: fn(*a),
            save_streams=self.store.save,
            notify_stream_changed=lambda key, source=None: self.notified.append(key),
            log_line=lambda *a, **k: None,
            set_status=lambda text: None,
            root=SimpleNamespace(after=lambda *a: None),
        )
        tab = object.__new__(PlaylistTab)
        tab.app, tab.refresh_button, tab.fallback_dialog = app, None, None
        tab._update_row = tab._check_in_background = lambda key: None
        tab._refresh = self.run = _RefreshRun(list(keys))
        self.tab = tab

    def pump(self, times=1):
        for _ in range(times):
            self.tab._next_manual_start = 0.0
            self.tab._refresh_pump()


def test_successful_primary_does_not_run_fallback(tmp_path):
    env = _Env(tmp_path, primary="http://new/x.m3u8")
    env.pump(2)
    assert not env.fallback_calls
    assert env.store.records["a"].url == "http://new/x.m3u8" and env.run.captured == 1


def test_failed_primary_saves_fallback_result_automatically(tmp_path):
    env = _Env(tmp_path)
    env.pump(2)
    assert [(c[0], [s.url for s in c[1]]) for c in env.fallback_calls] == [("a", PAGES)]
    assert env.fallback_calls[0][1] == env.store.records["a"].fallback_sources   # ID + workflow
    assert env.run.done == 0 and env.tab._refresh is env.run
    env.pending[0].set_result({"url": "http://good/v.m3u8", "referer": "http://f2/"})
    env.pump()
    saved = StreamStore(env.store.path)
    saved.load()
    record = saved.records["a"]
    assert record.url == "http://good/v.m3u8" and record.status == ST_OK
    assert record.fallback_urls == PAGES
    assert env.notified == ["a"] and env.run.captured == 1 and env.tab._refresh is None


def test_all_fail_counts_once_and_queue_continues(tmp_path):
    env = _Env(tmp_path, keys=("a", "b"))
    env.pump(2)
    assert len(env.captures) == 1          # fallback-ul ocupă slotul
    env.pending[0].set_result(None)
    env.pump(2)
    assert env.captures == ["http://p/a", "http://p/b"]
    env.pending[1].set_result(None)
    env.pump()
    assert env.run.failed == 2 and env.run.done == 2 and env.tab._refresh is None
    assert env.store.records["a"].url == "http://old/a.m3u8"


def test_no_fallbacks_keeps_old_behaviour(tmp_path):
    env = _Env(tmp_path, fallbacks=[])
    env.pump(2)
    assert not env.fallback_calls and env.run.failed == 1 and env.tab._refresh is None


def test_stop_cancels_and_nothing_is_saved(tmp_path):
    env = _Env(tmp_path)
    env.pump(2)
    env.tab._stop_refresh("oprit")
    assert env.pending[0].cancelled()
    env.pump()
    assert env.store.records["a"].url == "http://old/a.m3u8" and not env.notified


def test_newer_stream_is_not_overwritten(tmp_path):
    env = _Env(tmp_path)
    env.pump(2)
    env.store.set_found("a", "http://newer/n.m3u8")
    env.pending[0].set_result({"url": "http://good/v.m3u8", "referer": ""})
    env.pump()
    assert env.store.records["a"].url == "http://newer/n.m3u8"


def test_long_fallback_is_not_cut_by_primary_timeout(tmp_path):
    env = _Env(tmp_path)
    env.pump(2)
    env.run.inflight["a"].started = time.monotonic() - 200
    env.pump()
    assert not env.pending[0].cancelled()


def test_refresh_drives_the_real_sequential_engine(tmp_path):
    class Engine(FallbackMixin):
        tried = []

        def _emit(self, *a, **k):
            pass

        async def _try_fallback_source(self, source, report):
            self.tried.append(source)
            if source == PAGES[1]:
                return StreamCandidate("http://good/v.m3u8", source, "GET", 200, "", "xhr"), ""
            return None, "invalid"

    env = _Env(tmp_path)
    engine = Engine()
    env.tab.app.browser.test_fallbacks = lambda *a: _done(asyncio.run(engine._test_fallbacks(*a)))
    env.pump(3)
    assert engine.tried == PAGES[:2]
    assert env.store.records["a"].url == "http://good/v.m3u8"


def test_dialog_events_still_reach_the_dialog(tmp_path):
    env = _Env(tmp_path)
    dialog = object.__new__(FallbackDialog)
    dialog.key, dialog.run_id, dialog.results = "a", 99, {}
    dialog.refresh = dialog._index = lambda *a: None
    env.tab.fallback_dialog = dialog
    env.tab.handle_event(Event(Kind.FALLBACK, "x", {"key": "a", "run_id": 99, "index": 0, "status": "GOOD"}))
    assert dialog.results[0]["status"] == "GOOD"
