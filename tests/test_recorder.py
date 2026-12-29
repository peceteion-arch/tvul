"""Recorder: format, persistență, dialog și blocarea operațiilor automate (fără browser)."""

import asyncio
import queue
from types import SimpleNamespace

import pytest

from tvtester.catalog.entries import StreamRecord
from tvtester.catalog.store import StreamStore
from tvtester.catalog.workflow import click_count, validate_workflow
from tvtester.engine import recorder
from tvtester.engine.core import BrowserCore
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


# ---------- structuri malformate ----------

def _broken(path, value):
    workflow = flow()
    target = workflow
    for step in path[:-1]:
        target = target[step]
    target[path[-1]] = value
    return workflow


@pytest.mark.parametrize("path, value", [
    (("schema_version",), True), (("schema_version",), "1"),
    (("initial_url",), 5), (("initial_url",), ""),
    (("actions",), None), (("actions",), {}), (("actions",), [None]), (("actions",), ["click"]),
    (("actions", 0), []), (("actions", 0, "frame"), "main"), (("actions", 0, "frame"), [1]),
    (("actions", 0, "frame"), None), (("actions", 0, "frame", "chain"), "x"),
    (("actions", 0, "frame", "chain"), [None]), (("actions", 0, "locators"), 5),
    (("actions", 0, "locators"), {"count": 1}), (("actions", 0, "locators"), None),
    (("actions", 0, "locators"), ["id"]), (("actions", 0, "locators"), [None]),
    (("actions", 0, "locators", 0, "count"), True),
    (("actions", 0, "locators", 0, "count"), "1"),
])
def test_malformed_workflows_are_rejected_without_exceptions(path, value):
    assert validate_workflow(_broken(path, value))


# ---------- corelarea navigărilor cu clickurile ----------

class Frame:
    def __init__(self, url, parent=None):
        self.url, self.parent_frame, self.name, self.child_frames = url, parent, "", []


def _recording(monkeypatch):
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(recorder, "time", SimpleNamespace(monotonic=lambda: clock.now))
    recording = recorder.Recording(1, "http://tv/", lambda _r: None)
    recording.page = SimpleNamespace(url="http://tv/", main_frame=Frame("http://tv/"))
    recording._loading = False
    recording._spawn = lambda coroutine: coroutine.close()
    return recording, clock


def _click(recording):
    recording.on_binding(recording.page.main_frame, {"locators": [{"count": 1}]})


def _navigated(recording):
    return [a["frame"]["url"] for a in recording.actions if a["type"] != "click"]


def test_iframe_navigation_is_tied_to_a_recent_click_only(monkeypatch):
    recording, clock = _recording(monkeypatch)
    main = recording.page.main_frame
    recording._on_navigated(Frame("http://early/", main))      # fără niciun click
    _click(recording)
    clock.now += 20                                            # player întârziat
    player = Frame("http://player/", main)
    recording._on_navigated(player)
    clock.now += 20                                            # peste fereastră, dar în player
    inner = Frame("http://inner/", player)
    recording._on_navigated(inner)
    recording._on_navigated(Frame("http://unrelated/", main))  # alt iframe: mult prea târziu
    clock.now += 600
    recording._on_navigated(Frame("http://late/", inner))
    assert _navigated(recording) == ["http://player/", "http://inner/"]
    assert [a["after_seq"] for a in recording.actions[1:]] == [1, 1]


def test_new_click_drops_old_correlation_and_main_navigation_is_kept(monkeypatch):
    recording, clock = _recording(monkeypatch)
    main = recording.page.main_frame
    _click(recording)
    player = Frame("http://player/", main)
    recording._on_navigated(player)
    clock.now += 100
    _click(recording)
    clock.now += 31
    recording._on_navigated(Frame("http://stale/", player))
    main.url = "http://tv/next"
    recording._on_navigated(main)                              # pagina reală: se păstrează
    recording._on_navigated(Frame("http://ticker/", main))     # nu moștenește nimic de la ea
    assert _navigated(recording) == ["http://player/", "http://tv/next"]


# ---------- curățarea sesiunii (engine și pagină false) ----------

class FakePage:
    def __init__(self, fail="", gate=None):
        self.fail, self.gate, self.url = fail, gate, "http://tv/"
        self.listeners, self.bindings = [], []
        self.frames = []

    async def _step(self, name):
        if self.gate and self.gate[0] == name:
            await self.gate[1].wait()
        if self.fail == name:
            raise RuntimeError(f"defect la {name}")

    def on(self, event, handler):
        self.listeners.append((event, handler))

    def remove_listener(self, event, handler):
        self.listeners.remove((event, handler))

    async def expose_binding(self, name, _fn):
        await self._step("expose_binding")
        self.bindings.append(name)

    async def add_init_script(self, _script):
        await self._step("add_init_script")

    async def goto(self, *a, **k):
        await self._step("goto")

    async def bring_to_front(self):
        await self._step("bring_to_front")

    def is_closed(self):
        return False


class FakeEngine(RecorderMixin):
    _context, _closing = object(), False

    def __init__(self, page, fail=""):
        self.page, self.fail, self.events, self.activity = page, fail, [], ""

    def _emit(self, kind, message="", data=None):
        if data:
            self.events.append((data["session"], data["state"]))

    def _reset_session(self, activity=""):
        self.activity = activity

    async def _stop_embed_capture(self):
        if self.fail == "stop_capture":
            raise RuntimeError("defect captură")

    async def _ensure_page(self):
        if self.fail == "ensure_page":
            raise RuntimeError("defect pagină")
        return self.page


@pytest.mark.parametrize("step", ["stop_capture", "ensure_page", "expose_binding",
                                  "add_init_script", "goto", "bring_to_front"])
def test_unexpected_start_error_leaves_a_clean_recorder(step):
    page = FakePage(fail=step)
    engine = FakeEngine(page, fail=step)

    async def run():
        assert await engine._start_recording(1, "http://tv/") is False
        assert engine._recording is None and not page.listeners
        assert engine.events == [(1, "failed")] and engine.activity == ""
        engine.fail = page.fail = ""
        assert await engine._start_recording(2, "http://tv/")
        await engine._cancel_recording(2)

    asyncio.run(run())
    assert engine._recording is None and not page.listeners


@pytest.mark.parametrize("method", ["finish", "detach"])
def test_unexpected_stop_error_still_ends_the_session(method, monkeypatch):
    page = FakePage()
    engine = FakeEngine(page)

    async def boom(_self):
        raise RuntimeError("defect la finalizare")

    async def run():
        await engine._start_recording(1, "http://tv/")
        monkeypatch.setattr(recorder.Recording, method, boom)
        assert await engine._stop_recording(1) is None
        assert engine._recording is None and engine.events[-1] == (1, "failed")

    asyncio.run(run())


@pytest.mark.parametrize("step", ["expose_binding", "add_init_script", "goto", "bring_to_front"])
def test_cancel_during_start_leaks_nothing(step):
    async def run():
        release = asyncio.Event()
        page = FakePage(gate=(step, release))
        engine = FakeEngine(page)
        first = asyncio.ensure_future(engine._start_recording(1, "http://tv/"))
        await asyncio.sleep(0.01)
        await engine._cancel_recording(1)
        second = asyncio.ensure_future(engine._start_recording(2, "http://tv/"))
        await asyncio.sleep(0.01)
        release.set()
        assert await first is False and await second is True
        assert len(page.bindings) == 1
        assert len(page.listeners) == 3               # doar ale sesiunii a doua
        await engine._cancel_recording(2)
        assert not page.listeners and engine._recording is None
        assert (1, "recording") not in engine.events and (1, "failed") not in engine.events

    asyncio.run(run())


# ---------- oprirea thread-ului engine-ului (fără browser) ----------

def test_late_loop_stop_does_not_interrupt_shutdown():
    finished = []

    class Core(BrowserCore):
        async def _launch(self, _url):
            self._ready.set()

        async def _shutdown(self):
            asyncio.get_running_loop().call_soon(asyncio.get_running_loop().stop)
            await asyncio.sleep(0.05)
            finished.append(True)

    engine = Core(queue.Queue())
    engine.start("http://tv/")
    assert engine._ready.wait(5)
    engine.stop()
    engine._thread.join(5)
    assert finished == [True] and not engine.is_alive()
