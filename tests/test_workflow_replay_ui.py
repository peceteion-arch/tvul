"""Dialogul și refresh-ul automat transmit sursele complete, cu workflow-ul pe ID-ul lor."""

from types import SimpleNamespace

from test_refresh_fallback import _Env, PAGES

from tvtester.ui.fallback_dialog import FallbackDialog


def flow(url):
    return {"schema_version": 1, "initial_url": url, "actions": [
        {"seq": 1, "type": "click", "frame": {"url": url, "chain": []},
         "locators": [{"kind": "id", "value": "play", "count": 1, "unique": True}]}]}


def dialog_for(env):
    sent = []
    dialog = object.__new__(FallbackDialog)
    dialog.key, dialog.results, dialog.future, dialog.recording = "a", {}, None, None
    dialog.app = SimpleNamespace(
        streams=env.store, save_streams=env.store.save, safe=lambda fn, *a: fn(*a),
        browser=SimpleNamespace(test_fallbacks=lambda key, items, run: sent.append(items)))
    dialog.tab = SimpleNamespace(_update_row=lambda key: None)
    dialog.refresh = lambda *a: None
    return dialog, sent


def test_dialog_keeps_workflow_on_its_source_after_reorder_and_edit(tmp_path):
    env = _Env(tmp_path)
    first, second = [s.id for s in env.store.records["a"].fallback_sources][:2]
    assert env.store.set_workflow("a", second, flow(PAGES[1]))
    dialog, sent = dialog_for(env)
    dialog._index = lambda: 1
    dialog.move(-1)
    dialog._index, dialog._ask = lambda: 0, lambda *a, **k: "http://nou/"
    warnings = []
    dialog._warn = warnings.append
    dialog.edit()
    assert len(warnings) == 1
    dialog.test()
    items = {s.id: s for s in sent[0]}
    assert [s.id for s in sent[0]][:2] == [second, first]
    assert items[second].url == "http://nou/" and items[second].workflow == flow(PAGES[1])
    assert items[first].workflow is None
    items[second].workflow["actions"].clear()               # engine-ul primește copii
    assert env.store.records["a"].fallback_sources[0].workflow == flow(PAGES[1])


def test_automatic_refresh_sends_workflow_with_the_right_id(tmp_path):
    env = _Env(tmp_path, primary="")
    second = env.store.records["a"].fallback_sources[1].id
    assert env.store.set_workflow("a", second, flow(PAGES[1]))
    env.pump(3)
    sent = env.fallback_calls[0][1]
    assert [s.id for s in sent] == [s.id for s in env.store.records["a"].fallback_sources]
    assert [s.id for s in sent if s.workflow] == [second]
    assert sent[1].workflow == flow(PAGES[1])
    assert sent[1] is not env.store.records["a"].fallback_sources[1]
