"""Recorder: format, persistență, dialog și blocarea operațiilor automate (fără browser)."""

import asyncio
from types import SimpleNamespace

from tvtester.catalog.entries import StreamRecord
from tvtester.catalog.store import StreamStore
from tvtester.catalog.workflow import click_count, validate_workflow
from tvtester.engine.recorder import RecorderMixin, sanitize_url
from tvtester.ui.fallback_dialog import FallbackDialog

URLS = ["http://f1/", "http://f2/", "http://f3/"]


def flow(url="http://f2/", clicks=1):
    return {"schema_version": 1, "initial_url": url, "actions": [
        {"seq": n + 1, "type": "click", "frame": {"url": url, "chain": []},
         "locators": [{"kind": "id", "value": "play", "count": 1, "unique": True}]}
        for n in range(clicks)]}


def test_incomplete_workflows_are_rejected():
    assert validate_workflow(flow()) == ""
    assert "niciun click" in validate_workflow(flow(clicks=0))
    ambiguous = flow()
    ambiguous["actions"][0]["locators"][0]["count"] = 2
    assert "unic" in validate_workflow(ambiguous)
    lost = flow()
    lost["actions"][0]["frame"]["chain"] = None
    assert "frame" in validate_workflow(lost)
    assert validate_workflow({"actions": []}) and validate_workflow(None)


def test_urls_lose_credentials():
    url = sanitize_url("https://ion:parola@tv.ro/p?ch=1&token=abc&x=" + "a" * 30 + "#access_token=zz")
    assert url == "https://tv.ro/p?ch=1&token=***&x=***#access_token=***"
    assert sanitize_url("data:text/html,secret") == "data:"


def _store(tmp_path):
    store = StreamStore(tmp_path / "streams.json", seed_path=tmp_path / "none.json")
    store.records["a"] = StreamRecord(url="http://a/x.m3u8", fallback_urls=URLS)
    return store


def _reload(store):
    loaded = StreamStore(store.path, seed_path=store.seed_path)
    loaded.load()
    return loaded.records["a"].fallback_sources


def test_set_workflow_targets_one_source_by_id(tmp_path):
    store = _store(tmp_path)
    ids = [s.id for s in store.records["a"].fallback_sources]
    assert store.set_workflow("a", ids[0], flow("http://f1/"))
    store.records["a"].fallback_sources.reverse()
    assert store.set_workflow("a", ids[1], flow())
    assert store.set_workflow("a", ids[1], flow(clicks=2))
    assert not store.set_workflow("a", "lipsă", flow())
    assert not store.set_workflow("a", ids[2], flow(clicks=0))
    store.save()

    saved = {s.id: s for s in _reload(store)}
    assert list(saved) == ids[::-1]
    assert (saved[ids[1]].workflow_version, click_count(saved[ids[1]].workflow)) == (2, 2)
    assert saved[ids[0]].workflow == flow("http://f1/") and saved[ids[0]].workflow_version == 1
    assert saved[ids[2]].workflow is None


class Dialog:
    def __init__(self, tmp_path):
        self.store = _store(tmp_path)
        self.calls, self.warnings = [], []

        def call(name):
            return lambda *args: self.calls.append((name, args)) or object()

        box = object.__new__(FallbackDialog)
        box.app = SimpleNamespace(
            streams=self.store, save_streams=self.store.save, safe=lambda fn, *a: fn(*a),
            browser=SimpleNamespace(start_recording=call("start"), stop_recording=call("stop"),
                                    cancel_recording=call("cancel")))
        box.tab = SimpleNamespace(_update_row=lambda key: None, _refresh=None, fallback_dialog=box)
        box.key, box.results, box.future, box.recording, box.run_id = "a", {}, None, None, 0
        box.refresh = lambda select=None: None
        box._warn = self.warnings.append
        box.win = SimpleNamespace(destroy=lambda: None)
        box._index = lambda: 1
        self.box = box

    def session(self):
        return self.box.recording[0]

    def sources(self):
        return self.store.records["a"].fallback_sources


def test_dialog_saves_on_the_selected_id_and_locks_the_list(tmp_path):
    env = Dialog(tmp_path)
    target = env.sources()[1].id
    env.box.record()
    assert env.calls[-1] == ("start", (env.session(), "http://f2/"))

    env.box.move(-1)
    env.box.remove()
    env.box.test()
    assert [s.url for s in env.sources()] == URLS
    env.sources().reverse()           # poziția se schimbă, ID-ul nu

    env.box.stop_recording()
    env.box.on_recorder_event({"session": env.session(), "state": "finished", "workflow": flow()})
    assert env.box.recording is None
    assert {s.id: s.workflow for s in _reload(env.store)}[target] == flow()
    assert sum(s.workflow is not None for s in env.sources()) == 1


def test_cancel_close_and_failure_keep_previous_workflow(tmp_path):
    env = Dialog(tmp_path)
    old = flow()
    env.store.set_workflow("a", env.sources()[1].id, old)

    env.box.record()                  # are deja workflow: trebuie «Reînregistrează»
    assert env.box.recording is None and env.warnings

    for ending in (env.box.cancel_recording, env.box.close):
        env.box.rerecord()
        session = env.session()
        ending()
        assert env.calls[-1] == ("cancel", (session,))
        env.box.on_recorder_event({"session": session, "state": "finished",
                                   "workflow": flow(clicks=3)})   # eveniment întârziat
    env.box.rerecord()
    env.box.on_recorder_event({"session": env.session(), "state": "failed", "reason": "închis"})
    assert env.sources()[1].workflow == old and env.sources()[1].workflow_version == 1


def test_no_recording_while_refresh_runs(tmp_path):
    env = Dialog(tmp_path)
    env.box.tab._refresh = object()
    env.box.record()
    assert env.box.recording is None and not env.calls


def test_automation_on_main_page_is_refused_while_recording():
    done = []

    class Base:
        def _emit(self, *args, **kwargs):
            pass

        async def _play(self):
            done.append("play")

        async def _open_page(self, url):
            done.append("open")
            return True

        async def _open_channel(self, url, _retry=True):
            done.append("channel")

    class Engine(RecorderMixin, Base):
        pass

    engine = Engine()

    async def run():
        await engine._play()
        await engine._open_page("x")
        await engine._open_channel("x")

    engine._recording = object()
    asyncio.run(run())
    assert done == []
    engine._recording = None
    asyncio.run(run())
    assert done == ["play", "open", "channel"]
