"""Pauza orară: logică pură + integrarea în planificator (ceas fals)."""

import json
import random
from datetime import datetime

import pytest

from tvtester.catalog.entries import ST_DEAD, CatalogEntry, StreamRecord
from tvtester.catalog.monitor import Monitor, MonitorPolicy, _iso
from tvtester.catalog.quiet import QuietHours, format_clock, parse_clock, quiet_from_settings
from tvtester.catalog.store import StreamStore
from tvtester.settings import Settings


def at(h, m=0, s=0, day=27):
    return datetime(2026, 11, day, h, m, s).timestamp()   # oră locală, indiferent de fusul mașinii


NIGHT = QuietHours(True, parse_clock("00:00"), parse_clock("06:00"))
WRAP = QuietHours(True, parse_clock("22:00"), parse_clock("06:00"))


@pytest.mark.parametrize("text,minutes", [("6", 360), ("6:30", 390), ("06:30", 390), ("0630", 390),
                                          ("00:00", 0), ("23:59", 1439), (" 7 ", 420)])
def test_parse_clock_accepts_common_formats(text, minutes):
    assert parse_clock(text) == minutes


@pytest.mark.parametrize("bad", ["", "abc", "24:00", "12:60", "1:2", "-1", "6.30", "99"])
def test_parse_clock_rejects_garbage(bad):
    with pytest.raises(ValueError):
        parse_clock(bad)


def test_format_clock_roundtrip():
    assert format_clock(0) == "00:00" and format_clock(390) == "06:30" and format_clock(1439) == "23:59"
    assert all(parse_clock(format_clock(m)) == m for m in range(0, 1440, 7))


def test_simple_window_boundaries_start_inclusive_end_exclusive():
    assert NIGHT.is_quiet(at(0, 0))                 # 00:00 fix: începe
    assert NIGHT.is_quiet(at(3, 30))
    assert NIGHT.is_quiet(at(5, 59, 59))
    assert not NIGHT.is_quiet(at(6, 0))             # 06:00 fix: s-a terminat
    assert not NIGHT.is_quiet(at(12, 0)) and not NIGHT.is_quiet(at(23, 59))


def test_window_crossing_midnight():
    assert WRAP.is_quiet(at(22, 0)) and WRAP.is_quiet(at(23, 59)) and WRAP.is_quiet(at(0, 0))
    assert WRAP.is_quiet(at(5, 59)) and not WRAP.is_quiet(at(6, 0)) and not WRAP.is_quiet(at(21, 59))


def test_disabled_or_empty_window_never_quiet():
    assert not QuietHours(False, 0, 360).is_quiet(at(3))
    same = QuietHours(True, 600, 600)                # început = sfârșit: interval gol, NU 24 h
    assert not same.active and not same.is_quiet(at(10)) and not same.is_quiet(at(3))


def test_seconds_left():
    assert NIGHT.seconds_left(at(5, 0)) == 3600
    assert NIGHT.seconds_left(at(5, 59, 30)) == 30
    assert NIGHT.seconds_left(at(7)) == 0
    assert WRAP.seconds_left(at(23, 0)) == 7 * 3600           # până mâine la 06:00
    assert WRAP.seconds_left(at(2, 0)) == 4 * 3600            # după miezul nopții: până azi la 06:00


def test_label():
    assert NIGHT.label == "00:00–06:00" and NIGHT.end_label == "06:00"


def test_from_settings_and_corrupted_json_falls_back(tmp_path):
    s = Settings(quiet_enabled=True, quiet_start="22:30", quiet_end="7")
    q = quiet_from_settings(s)
    assert (q.enabled, q.start_min, q.end_min) == (True, 22 * 60 + 30, 7 * 60)
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"quiet_enabled": True, "quiet_start": "25:99", "quiet_end": "abc"}))
    loaded = Settings.load(path)
    assert (loaded.quiet_start, loaded.quiet_end) == ("00:00", "06:00") and loaded.quiet_enabled


# ---------- integrarea în planificator ----------

class Clock:
    def __init__(self, ts):
        self.now = ts

    def __call__(self):
        return self.now


def make(quiet, start_ts):
    clock = Clock(start_ts)
    mon = Monitor(lambda: MonitorPolicy(gap_min_s=3, gap_max_s=3), clock, random.Random(1),
                  quiet_fn=lambda: quiet)
    e = CatalogEntry(key="c", source_label="C", label="C", embed_url="https://s/c.html")
    st = StreamStore.__new__(StreamStore)
    st.records = {"c": StreamRecord(url="http://cdn/c/s.m3u8")}
    return mon, clock, e, st


def test_nothing_is_scheduled_during_quiet_hours_and_resumes_after():
    mon, clock, e, st = make(NIGHT, at(3, 0))
    rec = st.get("c")
    rec.next_check = _iso(at(2, 0))                         # datorat de mult
    assert mon.is_quiet() and mon.due_checks([e], st) == [], "nicio verificare în pauză"

    rec.refresh_due = _iso(at(2, 30))                       # reîncercare datorată
    assert mon.pick_refresh([e], st) is None, "nicio captură în pauză"
    assert mon.status_text(rec, e) == "pauză orară până la 06:00"

    clock.now = at(6, 0)                                    # pauza s-a terminat
    assert not mon.is_quiet()
    assert mon.pick_refresh([e], st) == "c", "reia imediat ce s-a terminat pauza"
    rec.refresh_due = ""
    assert mon.due_checks([e], st) == ["c"]


def test_quiet_does_not_consume_attempts_or_change_state():
    mon, clock, e, st = make(NIGHT, at(3, 0))
    rec = st.get("c")
    mon.on_check(rec, e, ST_DEAD)                           # avarie începută înainte de pauză
    before = (rec.attempts, rec.giveups, rec.refresh_due)
    for _ in range(20):
        clock.now += 600
        assert mon.pick_refresh([e], st) is None or not mon.is_quiet()
        if mon.is_quiet():
            assert (rec.attempts, rec.giveups, rec.refresh_due) == before


def test_inflight_capture_is_not_cancelled_by_quiet_start_but_nothing_new_starts():
    mon, clock, e, st = make(NIGHT, at(23, 59))
    rec = st.get("c")
    mon.on_check(rec, e, ST_DEAD)
    key = mon.pick_refresh([e], st)
    assert key == "c"
    mon.mark_capture_started(key, rec)
    clock.now = at(0, 1)                                    # a început pauza cu captura în curs
    assert "c" in mon.inflight                              # nu se anulează de planificator
    assert mon.on_capture_result("c", rec, e, captured=True) == "captured"
    assert mon.pick_refresh([e], st) is None


def test_no_quiet_fn_means_never_quiet():
    clock = Clock(at(3))
    mon = Monitor(lambda: MonitorPolicy(), clock, random.Random(1))
    assert not mon.is_quiet() and mon.quiet_info() == (0.0, "")
