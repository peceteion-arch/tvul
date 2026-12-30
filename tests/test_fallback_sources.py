"""Modelul structurat al surselor fallback și persistența lui în streams.json."""

import json
import shutil
import uuid
from types import SimpleNamespace

import pytest

from tvtester.catalog import store as catalog_store
from tvtester.catalog.entries import FallbackSource, StreamRecord
from tvtester.catalog.store import StreamStore
from tvtester.ui.fallback_dialog import FallbackDialog

URLS = ["http://f1/", "http://f2/", "http://f3/"]
FLOW = {"steps": [{"action": "click", "selector": "#play"}]}


def _write(path, streams):
    path.write_text(json.dumps({"version": 1, "streams": streams}), encoding="utf-8")


def _load(path):
    store = StreamStore(path, seed_path=path.with_name("none.json"))
    store.load()
    return store


def _rows(path):
    return json.loads(path.read_text(encoding="utf-8"))["streams"]


def _ids(record):
    return [s.id for s in record.fallback_sources]


def test_old_format_is_migrated_without_loss(tmp_path):
    path = tmp_path / "streams.json"
    _write(path, {
        "a": {"url": "http://a/x.m3u8", "status": "ok", "attempts": 2,
              "fallback_urls": URLS, "extra": "păstrat"},
        "b": {"url": "http://b/x.m3u8"},
    })
    original = path.read_bytes()

    store = _load(path)

    assert store.records["a"].fallback_urls == URLS
    assert (store.records["a"].status, store.records["a"].attempts) == ("ok", 2)
    assert store.records["b"].url == "http://b/x.m3u8"
    assert all(uuid.UUID(i).version == 4 for i in _ids(store.records["a"]))
    row = _rows(path)["a"]
    assert "fallback_urls" not in row and row["extra"] == "păstrat"
    assert [s["url"] for s in row["fallback_sources"]] == URLS
    assert all(s["workflow"] is None and s["workflow_version"] is None
               for s in row["fallback_sources"])
    backups = list(tmp_path.glob("streams.json.pre-fallback-*"))
    assert len(backups) == 1 and backups[0].read_bytes() == original
    assert _ids(_load(path).records["a"]) == _ids(store.records["a"])  # fără save() explicit


def test_new_format_round_trip_does_not_rewrite(tmp_path):
    path = tmp_path / "streams.json"
    store = StreamStore(path)
    source = FallbackSource(url=URLS[0], workflow=FLOW, workflow_version=3)
    store.records["a"] = StreamRecord(url="http://a/x.m3u8", fallback_sources=[source])
    store.save()
    before = path.read_bytes()

    loaded = _load(path)

    assert loaded.records["a"].fallback_sources == [source]
    assert path.read_bytes() == before
    assert not list(tmp_path.glob("streams.json.pre-fallback-*"))
    assert "fallback_urls" not in _rows(path)["a"]


@pytest.fixture
def dialog(tmp_path):
    store = StreamStore(tmp_path / "streams.json")
    store.records["a"] = StreamRecord(url="http://a/x.m3u8", fallback_urls=URLS)
    store.records["a"].fallback_sources[1].workflow = FLOW
    store.records["a"].fallback_sources[1].workflow_version = 1
    box = object.__new__(FallbackDialog)
    box.app = SimpleNamespace(streams=store, save_streams=store.save)
    box.tab = SimpleNamespace(_update_row=lambda key: None)
    box.key, box.results, box.future = "a", {}, None
    box.refresh = lambda select=None: None
    return box


def _saved(box):
    return _load(box.app.streams.path).records["a"].fallback_sources


def test_dialog_keeps_ids_and_workflow_on_move_edit_add_remove(dialog):
    first, second, third = [s.id for s in dialog.app.streams.records["a"].fallback_sources]

    dialog._index = lambda: 1
    dialog.move(-1)
    assert [s.id for s in _saved(dialog)] == [second, first, third]

    dialog._index = lambda: 0
    dialog._ask = lambda initial="", skip=None: "http://nou/"
    warnings = []
    dialog._warn = warnings.append
    dialog.edit()
    assert len(warnings) == 1 and "Reînregistrează" in warnings[0]
    edited = _saved(dialog)[0]
    assert (edited.id, edited.url, edited.workflow, edited.workflow_version) == (
        second, "http://nou/", FLOW, 1)

    dialog.add()
    assert [s.id for s in _saved(dialog)][:3] == [second, first, third]
    assert len({s.id for s in _saved(dialog)}) == 4

    dialog._index = lambda: 1
    dialog.remove()
    kept = _saved(dialog)
    assert [s.id for s in kept][:2] == [second, third] and kept[0].workflow == FLOW


def test_new_stream_url_keeps_sources_and_workflow(dialog):
    store = dialog.app.streams
    before = store.records["a"].fallback_sources
    assert store.set_found("a", "http://a/nou.m3u8", "http://ref/")
    store.apply_check("a", "ok")
    store.save()
    after = _saved(dialog)
    assert after == before and after[1].workflow == FLOW
    assert after[1].workflow is not before[1].workflow


def test_fallback_urls_is_read_only_view():
    record = StreamRecord(url="u", fallback_urls=URLS)
    record.fallback_urls.append("http://altceva/")
    assert record.fallback_urls == URLS
    with pytest.raises(AttributeError):
        record.fallback_urls = []
    with pytest.raises(TypeError):
        StreamRecord(url="u", fallback_urls=URLS, fallback_sources=[])


@pytest.mark.parametrize("value", [None, "http://x/", 5, {}, []])
def test_invalid_containers_give_no_sources(value):
    for key in ("fallback_urls", "fallback_sources"):
        assert StreamRecord.from_dict({"url": "u", key: value}).fallback_sources == []


def test_invalid_and_incomplete_items(tmp_path):
    path = tmp_path / "streams.json"
    same = str(uuid.uuid4())
    _write(path, {
        "a": {"url": "u", "fallback_sources": [
            None, 7, "", {"id": same}, {"url": "  "},
            {"url": " http://f1/ ", "id": same},
            {"url": "http://f2/", "id": same, "workflow": "stricat", "workflow_version": 2},
            {"url": "http://f3/", "id": "nu-e-uuid", "workflow": FLOW, "workflow_version": "x"},
        ]},
        "b": {"url": "u", "fallback_sources": [{"url": "http://f4/", "id": same}]},
        "c": "nu e obiect",
    })

    store = _load(path)

    sources = store.records["a"].fallback_sources + store.records["b"].fallback_sources
    assert [s.url for s in sources] == ["http://f1/", "http://f2/", "http://f3/", "http://f4/"]
    assert sources[0].id == same and len({s.id for s in sources}) == 4
    assert (sources[1].workflow, sources[1].workflow_version) == ("stricat", 2)
    assert (sources[2].workflow, sources[2].workflow_version) == (FLOW, None)
    assert [s.id for s in _load(path).records["a"].fallback_sources] == _ids(store.records["a"])


def test_structured_list_wins_over_leftover_old_field():
    record = StreamRecord.from_dict(
        {"url": "u", "fallback_urls": ["http://vechi/"], "fallback_sources": [{"url": "http://nou/"}]})
    assert record.fallback_urls == ["http://nou/"]


def test_backup_failure_keeps_original_and_loads_data(tmp_path, monkeypatch, caplog):
    path = tmp_path / "streams.json"
    _write(path, {"a": {"url": "http://a/x.m3u8", "fallback_urls": URLS}})
    original = path.read_bytes()

    def fail(src, dst):
        assert dst != path
        dst.write_bytes(b"partial")
        raise OSError("disc plin")

    with monkeypatch.context() as patch:
        patch.setattr(shutil, "copy2", fail)
        store = _load(path)  # nu ridică

        assert store.records["a"].url == "http://a/x.m3u8"
        assert store.records["a"].fallback_urls == URLS
        assert path.read_bytes() == original
        assert "disc plin" in caplog.text and "nemodificat" in caplog.text

        with pytest.raises(OSError, match="nemodificat"):
            store.save()  # nici o salvare ulterioară nu suprascrie fără backup
        assert path.read_bytes() == original
        assert list(tmp_path.iterdir()) == [path]

    store.save()  # copierea reușește din nou: întâi backup, apoi format nou
    backup, = tmp_path.glob("streams.json.pre-fallback-*")
    assert backup.read_bytes() == original
    assert _ids(_load(path).records["a"]) == _ids(store.records["a"])


def _colliding_backup(tmp_path, monkeypatch):
    """streams.json vechi plus un backup care ocupă deja numele din aceeași secundă."""
    monkeypatch.setattr(catalog_store.time, "time", lambda: 1000.0)
    path = tmp_path / "streams.json"
    _write(path, {"a": {"url": "u", "fallback_urls": URLS}})
    older = tmp_path / "streams.json.pre-fallback-1000"
    older.write_bytes(b"backup vechi")
    return path, older


def test_backup_name_collision_keeps_older_backups(tmp_path, monkeypatch):
    path, older = _colliding_backup(tmp_path, monkeypatch)
    second = tmp_path / "streams.json.pre-fallback-1000-1"
    second.write_bytes(b"alt backup")
    original = path.read_bytes()

    _load(path)

    assert older.read_bytes() == b"backup vechi" and second.read_bytes() == b"alt backup"
    assert (tmp_path / "streams.json.pre-fallback-1000-2").read_bytes() == original
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "streams.json", older.name, second.name, "streams.json.pre-fallback-1000-2"]


@pytest.mark.parametrize("target", ["copy2", "replace"])
def test_backup_failure_with_collision_leaves_no_new_file(tmp_path, monkeypatch, target):
    path, older = _colliding_backup(tmp_path, monkeypatch)
    original = path.read_bytes()

    def fail(src, dst):
        if target == "copy2":
            dst.write_bytes(b"partial")
        raise OSError("disc plin")

    monkeypatch.setattr(catalog_store.shutil if target == "copy2" else catalog_store.os,
                        target, fail)
    store = _load(path)

    assert store.records["a"].fallback_urls == URLS
    assert path.read_bytes() == original and older.read_bytes() == b"backup vechi"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["streams.json", older.name]
    with pytest.raises(OSError, match="nemodificat"):
        store.save()
    assert path.read_bytes() == original
