"""Identitatea persistentă a canalelor: `source_channel_id` (UUID v4)."""

import json
import uuid
from datetime import datetime, timezone

import pytest

from central_sync.sources.canale_tv_net import CanaleTvNetAdapter
from central_sync.sources.tvtun import TvtunAdapter
from tvtester.catalog.entries import CatalogEntry
from tvtester.catalog.store import Catalog, StreamStore
from tvtester.catalog.tvtun_store import MODE_LIVE, TvTunStore


def _is_uuid4(value):
    return str(uuid.UUID(value)) == value and uuid.UUID(value).version == 4


def _catalog(path):
    catalog = Catalog(path, default_path=path.parent / "none.json")
    catalog.load()
    return catalog


def _tvtun(path):
    store = TvTunStore(path)
    store.load()
    return store


def _entry(name):
    return CatalogEntry(key=name, source_label=name, label=name,
                        embed_url=f"https://example.com/{name}")


# (încărcător, numele listei din JSON, rândurile unui fișier vechi)
FILES = [
    pytest.param(_catalog, "entries",
                 [{"key": "a", "label": "A"}, {"key": "b", "label": "B"}], id="channels"),
    pytest.param(_tvtun, "channels",
                 [{"key": "a", "url": "https://tvtun.com/a"},
                  {"key": "b", "url": "https://tvtun.com/b"}], id="tvtun"),
]


def _write(path, name, rows):
    path.write_text(json.dumps({"version": 1, name: rows}), encoding="utf-8")


def _read(path, name):
    return json.loads(path.read_text(encoding="utf-8"))[name]


@pytest.mark.parametrize("load, name, rows", FILES)
def test_migration_generates_persists_and_is_stable(tmp_path, load, name, rows):
    path = tmp_path / "data.json"
    _write(path, name, rows)

    store = load(path)

    ids = [e.source_channel_id for e in store.entries]
    assert all(_is_uuid4(i) for i in ids) and len(set(ids)) == 2
    # persistat imediat, fără save() explicit; restul rândului rămâne neatins
    assert _read(path, name) == [{**row, "source_channel_id": i} for row, i in zip(rows, ids)]

    before = path.read_bytes()
    assert [e.source_channel_id for e in load(path).entries] == ids
    assert path.read_bytes() == before
    store.save()
    assert [e.source_channel_id for e in load(path).entries] == ids


@pytest.mark.parametrize("load, name, rows", FILES)
@pytest.mark.parametrize("bad", [None, "", "abc", 7, str(uuid.uuid1()), uuid.uuid4().hex])
def test_only_invalid_ids_are_replaced(tmp_path, load, name, rows, bad):
    path = tmp_path / "data.json"
    good = str(uuid.uuid4())
    _write(path, name, [{**rows[0], "source_channel_id": good},
                        {**rows[1], "source_channel_id": bad}])

    first, second = load(path).entries

    assert first.source_channel_id == good
    assert _is_uuid4(second.source_channel_id)
    assert _read(path, name)[1]["source_channel_id"] == second.source_channel_id


@pytest.mark.parametrize("load, name, rows", FILES)
def test_duplicated_id_is_replaced_on_second_row(tmp_path, load, name, rows):
    path = tmp_path / "data.json"
    same = str(uuid.uuid4())
    _write(path, name, [{**row, "source_channel_id": same} for row in rows])

    first, second = load(path).entries

    assert first.source_channel_id == same
    assert second.source_channel_id != same
    assert load(path).entries[1].source_channel_id == second.source_channel_id


def test_migration_keeps_unknown_data(tmp_path):
    path = tmp_path / "channels.json"
    path.write_text(json.dumps({"extra": 1, "entries": [{"note": "fără nume"},
                                                        {"key": "a", "x": 2}]}),
                    encoding="utf-8")

    entry = _catalog(path).entries[0]

    assert json.loads(path.read_text(encoding="utf-8")) == {
        "extra": 1,
        "entries": [{"note": "fără nume"},
                    {"key": "a", "x": 2, "source_channel_id": entry.source_channel_id}],
    }


def test_seeded_catalog_persists_ids(tmp_path):
    default = tmp_path / "default.json"
    _write(default, "entries", [{"key": "a", "label": "A"}])
    original = default.read_bytes()
    catalog = Catalog(tmp_path / "channels.json", default_path=default)
    catalog.load()

    assert _catalog(tmp_path / "channels.json").entries[0].source_channel_id \
        == catalog.entries[0].source_channel_id
    assert default.read_bytes() == original


def test_catalog_edits_keep_id_and_new_channels_get_new_ones(tmp_path):
    path = tmp_path / "channels.json"
    catalog = _catalog(path)
    first = catalog.add(_entry("one"))
    second = catalog.add(_entry("two"))
    first_id, second_id = first.source_channel_id, second.source_channel_id
    assert first_id != second_id

    first.label = first.source_label = first.tvg_name = "Redenumit"
    first.embed_url = "https://example.com/alt"
    first.group = "Alt grup"
    catalog.set_epg(first.key, "x.ro", "manual")
    assert catalog.move(first.key, 1)
    catalog.save()

    reloaded = _catalog(path)
    assert reloaded.get("one").source_channel_id == first_id
    assert reloaded.get("one").key == "one"
    assert reloaded.get("two").source_channel_id == second_id

    assert reloaded.remove("one")
    again = reloaded.add(_entry("one"))
    assert again.key == "one"
    assert again.source_channel_id not in {first_id, second_id}


def test_tvtun_edits_keep_id_and_readd_gets_new_one(tmp_path):
    path = tmp_path / "tvtun.json"
    store = _tvtun(path)
    first = store.add("https://tvtun.com/one")
    second = store.add("https://tvtun.com/two")
    first_id = first.source_channel_id
    assert first_id != second.source_channel_id

    first.name = "Redenumit"
    first.url = "https://tvtun.com/alt"
    first.apply_scan({"mode": MODE_LIVE, "live_url": "https://s.example/1.m3u8"})
    store.entries.reverse()
    store.save()

    reloaded = _tvtun(path)
    assert reloaded.get("one").source_channel_id == first_id

    reloaded.remove("one")
    assert reloaded.add("https://tvtun.com/one").source_channel_id != first_id


def test_payload_sends_id_and_key_for_both_sources(tmp_path):
    now = datetime.now(timezone.utc)
    catalog = _catalog(tmp_path / "channels.json")
    entry = catalog.add(_entry("one"))
    tvtun = _tvtun(tmp_path / "tvtun.json")
    live = tvtun.add("https://tvtun.com/live")
    live.mode = MODE_LIVE
    streams = StreamStore(tmp_path / "streams.json")

    for adapter, local in ((CanaleTvNetAdapter(catalog, streams), entry),
                           (TvtunAdapter(tvtun), live)):
        for _ in range(2):  # stabil între sincronizări
            channel = adapter.build_payload(now, now)["channels"][0]
            assert channel["source_channel_key"] == local.key
            assert channel["source_channel_id"] == local.source_channel_id
