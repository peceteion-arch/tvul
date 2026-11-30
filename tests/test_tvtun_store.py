"""Canalele TvTun persistente: model, fișier, îmbinarea scanărilor, compatibilitate cu planificatorul."""

import json
import random
from datetime import datetime, timezone

import pytest

from tvtester.catalog.entries import RECHECK_OFF, ST_DEAD, ST_OK, ST_UNKNOWN
from tvtester.catalog.monitor import Monitor, MonitorPolicy, _iso, _ts
from tvtester.catalog.tvtun_store import (TvTunEntry, TvTunItem, TvTunStore, make_key,
                                          normalize_url, slug_from_url)

T0 = datetime(2026, 11, 27, 12, 0).timestamp()


def store_at(tmp_path):
    st = TvTunStore(tmp_path / "tvtun.json")
    st.load()
    return st


# ---------- linkuri ----------

@pytest.mark.parametrize("a,b", [
    ("https://tvtun.com/canal/?url=filme", "https://TVTUN.com/canal/?url=filme#frag"),
    ("https://tvtun.com/canal/?url=filme", "  https://tvtun.com/canal?url=filme  "),
])
def test_urls_equal_after_normalization(a, b):
    assert normalize_url(a) == normalize_url(b)


def test_different_channels_are_not_equal():
    assert normalize_url("https://tvtun.com/canal/?url=a") != normalize_url("https://tvtun.com/canal/?url=b")


def test_slug_prefers_url_param_then_last_segment():
    assert slug_from_url("https://tvtun.com/canal/?url=filme-box-office") == "filme-box-office"
    assert slug_from_url("https://tvtun.com/canal/digi24") == "digi24"
    assert make_key("Filme Box Office!") == "filme-box-office"


# ---------- adăugare / ștergere / persistență ----------

def test_add_dedupes_equivalent_links_and_schedules_first_scan_now(tmp_path):
    st = store_at(tmp_path)
    e = st.add("https://tvtun.com/canal/?url=filme-box-office")
    assert e and e.key == "filme-box-office" and e.display_name == "filme-box-office"
    assert e.next_check, "un canal nou e datorat imediat (cât permit ritmul și pauza orară)"
    assert st.add("https://TVTUN.com/canal?url=filme-box-office#x") is None, "același link"
    assert len(st.entries) == 1
    other = st.add("https://tvtun.com/canal/?url=filme-box-office&alt=1")   # link diferit, aceeași cheie
    assert other.key == "filme-box-office-2"


def test_everything_persists_across_restart(tmp_path):
    st = store_at(tmp_path)
    e = st.add("https://tvtun.com/canal/?url=a", name="Canal A", recheck_min=30, resolve_first=3)
    e.apply_scan({"mode": "VOD", "channel_name": "Canal A", "vod": [
        {"prog_id": "1", "title": "Film 1", "time_str": "20:00", "stream_url": "https://cdn/1.m3u8", "referer": "https://tvtun.com/"},
        {"prog_id": "2", "title": "Film 2", "time_str": "21:00"}]})
    e.attempts, e.giveups, e.errors = 2, 1, 1
    e.refresh_due = _iso(T0 + 90)
    e.enabled = False
    st.save()

    again = store_at(tmp_path)
    r = again.get("a")
    assert (r.name, r.recheck_min, r.resolve_first, r.enabled, r.mode) == ("Canal A", 30, 3, False, "VOD")
    assert [(i.prog_id, i.title, i.stream_url) for i in r.items] == [("1", "Film 1", "https://cdn/1.m3u8"), ("2", "Film 2", "")]
    assert (r.attempts, r.giveups, r.errors) == (2, 1, 1) and r.refresh_due == e.refresh_due
    assert r.last_scan


def test_remove(tmp_path):
    st = store_at(tmp_path)
    st.add("https://tvtun.com/canal/?url=a")
    assert st.remove("a") and not st.remove("a") and st.entries == []


def test_corrupt_file_is_preserved_and_store_starts_empty(tmp_path):
    path = tmp_path / "tvtun.json"
    path.write_text("{nu e json", encoding="utf-8")
    st = TvTunStore(path)
    st.load()
    assert st.entries == [] and list(tmp_path.glob("tvtun.json.corrupt-*"))


def test_hand_edited_garbage_is_tolerated(tmp_path):
    path = tmp_path / "tvtun.json"
    path.write_text(json.dumps({"channels": [
        "nu e dict", {"nu_are_url": 1}, {"url": ""},
        {"url": "https://tvtun.com/canal/?url=ok", "attempts": "abc", "giveups": -4, "errors": True,
         "recheck_min": "15", "resolve_first": 999, "mode": "ALTCEVA", "status": "???",
         "items": [{"prog_id": "1", "title": "bun"}, {"prog_id": "", "title": "x"}, 5]},
        {"url": "https://tvtun.com/canal/?url=ok"}]}), encoding="utf-8")
    st = TvTunStore(path)
    st.load()
    assert [e.key for e in st.entries] == ["ok", "ok-2"]            # chei unice
    e = st.entries[0]
    assert (e.attempts, e.giveups, e.errors) == (0, 0, 0)
    assert e.recheck_min == 15 and e.resolve_first == 30 and e.mode == "" and e.status == ST_UNKNOWN
    assert [i.prog_id for i in e.items] == ["1"]


# ---------- îmbinarea scanărilor ----------

def test_scan_merge_keeps_resolved_streams_for_surviving_programmes():
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a")
    e.apply_scan({"mode": "VOD", "channel_name": "Canal A", "vod": [
        {"prog_id": "1", "title": "Film 1", "stream_url": "https://cdn/1.m3u8", "referer": "R"},
        {"prog_id": "2", "title": "Film 2"}]})
    e.apply_scan({"mode": "VOD", "vod": [                           # scanare nouă, fără rezolvare
        {"prog_id": "2", "title": "Film 2"}, {"prog_id": "1", "title": "Film 1"},
        {"prog_id": "9", "title": "Film nou"}]})
    by = {i.prog_id: i for i in e.items}
    assert [i.prog_id for i in e.items] == ["2", "1", "9"]          # ordinea paginii
    assert by["1"].stream_url == "https://cdn/1.m3u8" and by["1"].referer == "R" and by["1"].resolved_at
    assert by["9"].stream_url == ""
    e.apply_scan({"mode": "VOD", "vod": [{"prog_id": "2", "title": "Film 2"}]})
    assert [i.prog_id for i in e.items] == ["2"], "programele dispărute de pe pagină ies din listă"


def test_scan_sets_name_only_once_and_records_errors():
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a")
    e.apply_scan({"mode": "LIVE", "channel_name": "Din pagină", "live_url": "http://cdn/a.m3u8", "live_referer": "R"})
    assert e.name == "Din pagină" and e.live_url == "http://cdn/a.m3u8"
    e.name = "Numele meu"
    e.apply_scan({"mode": "LIVE", "channel_name": "Altul", "reason": "nu a apărut niciun manifest"})
    assert e.name == "Numele meu", "numele ales de utilizator nu se suprascrie"
    assert e.live_url == "http://cdn/a.m3u8", "un scan eșuat nu șterge ultimul stream bun"
    assert e.last_error == "nu a apărut niciun manifest"
    e.apply_scan({"mode": "LIVE", "live_url": "http://cdn/a.m3u8"})
    assert e.last_error == ""


def test_new_live_url_resets_check_status():
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a")
    e.apply_scan({"mode": "LIVE", "live_url": "http://cdn/1.m3u8"})
    e.apply_check(ST_OK, "bun")
    assert e.status == ST_OK and e.last_ok
    e.apply_scan({"mode": "LIVE", "live_url": "http://cdn/1.m3u8"})
    assert e.status == ST_OK                                          # același URL: starea rămâne
    e.apply_scan({"mode": "LIVE", "live_url": "http://cdn/2.m3u8"})
    assert e.status == ST_UNKNOWN                                     # URL nou: de verificat


# ---------- compatibilitate cu planificatorul ----------

class Clock:
    def __init__(self):
        self.now = T0

    def __call__(self):
        return self.now


def test_entry_works_as_both_entry_and_record_for_the_monitor(tmp_path):
    st = store_at(tmp_path)
    e = st.add("https://tvtun.com/canal/?url=a")
    clock = Clock()
    mon = Monitor(lambda: MonitorPolicy(interval_min=60, gap_min_s=3, gap_max_s=3), clock, random.Random(2))

    e.next_check = _iso(T0 - 5)
    assert mon.due_checks(st.entries, st) == ["a"]                    # store.get(key) -> aceeași intrare
    assert mon.on_check(e, e, ST_DEAD) == "outage"                    # scanarea datorată pornește avaria
    assert mon.pick_refresh(st.entries, st) == "a"
    mon.mark_capture_started("a", e)
    assert e.attempts == 1 and e.refresh_due == ""
    assert mon.on_capture_result("a", e, e, captured=True) == "captured"
    assert mon.on_check(e, e, ST_OK) == "ok"                          # scanare reușită: următoarea peste interval
    assert (e.attempts, e.giveups) == (0, 0)
    assert 60 * 60 * 0.85 < _ts(e.next_check) - T0 < 60 * 60 * 1.15   # 60 min implicit ±jitter


def test_new_item_has_correct_defaults():
    """TvTunItem nou are valorile implicite corecte."""
    item = TvTunItem(
        prog_id="1",
        title="Film 1",
        stream_url="https://cdn/1.m3u8",
        resolved_at="2026-11-30T12:00:00",
    )
    assert item.status == ST_UNKNOWN
    assert item.detail == ""
    assert item.last_check == ""
    assert item.last_ok == ""
    assert item.next_check == ""
    assert item.refresh_due == ""
    assert item.attempts == 0
    assert item.giveups == 0
    assert item.errors == 0


def test_old_item_without_monitoring_fields_can_load():
    """Un item existent fără noile câmpuri (_compatibilitate_) se poate încărca."""
    item = TvTunItem.from_dict({
        "prog_id": "1",
        "title": "Film 1",
        "stream_url": "https://cdn/1.m3u8",
        "resolved_at": "2026-11-30T12:00:00",
    })
    assert item.prog_id == "1"
    assert item.title == "Film 1"
    assert item.status == ST_UNKNOWN  # default
    assert item.last_check == ""  # default
    assert item.next_check == ""  # default
    assert item.attempts == 0  # default


def test_serialization_preserves_monitoring_fields():
    """Serializarea/deserializarea păstrează noile câmpuri."""
    item = TvTunItem.from_dict({
        "prog_id": "1",
        "title": "Film 1",
        "stream_url": "https://cdn/1.m3u8",
        "resolved_at": "2026-11-30T12:00:00",
        "status": ST_DEAD,
        "detail": "file not found",
        "last_check": "2026-11-30T12:01:00",
        "last_ok": "2026-11-30T11:59:00",
        "next_check": "2026-11-30T13:00:00",
        "refresh_due": "2026-11-30T13:30:00",
        "attempts": 3,
        "giveups": 1,
        "errors": 2,
    })
    assert item.status == ST_DEAD
    assert item.detail == "file not found"
    assert item.last_check == "2026-11-30T12:01:00"
    assert item.last_ok == "2026-11-30T11:59:00"
    assert item.next_check == "2026-11-30T13:00:00"
    assert item.refresh_due == "2026-11-30T13:30:00"
    assert item.attempts == 3
    assert item.giveups == 1
    assert item.errors == 2

    # Verify serialization preserves all fields
    item_dict = item.to_dict()
    assert item_dict["status"] == ST_DEAD
    assert item_dict["detail"] == "file not found"
    assert item_dict["last_check"] == "2026-11-30T12:01:00"
    assert item_dict["last_ok"] == "2026-11-30T11:59:00"
    assert item_dict["next_check"] == "2026-11-30T13:00:00"
    assert item_dict["refresh_due"] == "2026-11-30T13:30:00"
    assert item_dict["attempts"] == 3


def test_apply_scan_preserves_monitoring_state_on_existing_progid():
    """TvTunEntry.apply_scan() păstrează starea monitorizării pentru același prog_id."""
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a")
    e.apply_scan({"mode": "VOD", "channel_name": "Canal A", "vod": [
        {
            "prog_id": "1",
            "title": "Film 1",
            "stream_url": "https://cdn/1.m3u8",
            "status": ST_DEAD,
            "detail": "not found",
            "last_check": "2026-11-30T12:00:00",
            "attempts": 3,
        }
    ]})
    # First scan
    item1 = e.items[0]
    assert item1.status == ST_DEAD
    assert item1.attempts == 3

    # Apply scan again with same prog_id but new fields
    e.apply_scan({"mode": "VOD", "vod": [
        {
            "prog_id": "1",
            "title": "Film 1",
            "status": ST_OK,  # Different status
            "detail": "ok now",
        }
    ]})

    # State should be preserved, not replaced with new values
    item1 = e.items[0]
    assert item1.prog_id == "1"
    assert item1.status == ST_DEAD  # Preserved from first scan
    assert item1.detail == "not found"
    assert item1.attempts == 3
    assert item1.last_check == "2026-11-30T12:00:00"


def test_apply_scan_does_not_transfer_monitoring_state_between_progs():
    """apply_scan() nu transferă starea de monitorizare între programe cu ID-uri diferite."""
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a")
    # Apply scan: two programs — prog 1 is dead (attempts=5), prog 2 has no stream yet
    e.apply_scan({"mode": "VOD", "channel_name": "Canal A", "vod": [
        {
            "prog_id": "1",
            "title": "Film 1",
            "stream_url": "https://cdn/1.m3u8",
            "status": ST_DEAD,
            "attempts": 5,
        },
        {
            "prog_id": "2",
            "title": "Film 2",
        },
    ]})

    by = {item.prog_id: item for item in e.items}
    assert by["1"].status == ST_DEAD
    assert by["1"].attempts == 5
    assert by["2"].status == ST_UNKNOWN, "prog 2 (new, no stream) should be default"
    assert by["2"].attempts == 0, "prog 2 must not inherit prog 1's attempts"

    # Re-scan: prog 1 still present (survives merge, state preserved), prog 2 still present
    e.apply_scan({"mode": "VOD", "channel_name": "Canal A", "vod": [
        {
            "prog_id": "1",
            "title": "Film 1",
        },
        {
            "prog_id": "2",
            "title": "Film 2",
        },
    ]})

    by = {item.prog_id: item for item in e.items}
    # prog 1 survived — its monitoring state is preserved from before
    assert by["1"].status == ST_DEAD
    assert by["1"].attempts == 5
    # prog 2 survived — its monitoring state is default (it was never checked)
    assert by["2"].status == ST_UNKNOWN
    assert by["2"].attempts == 0


def test_interval_off_stops_scheduling_for_that_channel(tmp_path):
    st = store_at(tmp_path)
    e = st.add("https://tvtun.com/canal/?url=a", recheck_min=RECHECK_OFF)
    mon = Monitor(lambda: MonitorPolicy(), Clock(), random.Random(2))
    e.next_check = _iso(T0 - 100)
    assert mon.due_checks(st.entries, st) == [] and mon.status_text(e, e) == "oprit"
