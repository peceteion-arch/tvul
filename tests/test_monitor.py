"""Teste pentru planificatorul de monitorizare: ceas fals, nicio așteptare reală."""

import random

import pytest

from tvtester.catalog.entries import (RECHECK_OFF, ST_DEAD, ST_ERROR, ST_OK, CatalogEntry,
                                      StreamRecord)
from tvtester.catalog.monitor import Monitor, MonitorPolicy, _iso, _ts, format_wait, parse_interval_text
from tvtester.catalog.store import StreamStore

T0 = 1_800_000_000.0


class Clock:
    def __init__(self):
        self.now = T0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def make(policy=None, n=1, **entry_kw):
    clock = Clock()
    policy = policy or MonitorPolicy()
    mon = Monitor(lambda: policy, clock, random.Random(7))
    entries, streams = [], StreamStore.__new__(StreamStore)
    streams.records = {}
    for i in range(n):
        e = CatalogEntry(key=f"c{i}", source_label=f"C{i}", label=f"C{i}",
                         embed_url=f"https://site/channel/c{i}.html", **entry_kw)
        entries.append(e)
        streams.records[e.key] = StreamRecord(url=f"http://cdn/c{i}/s.m3u8", referer="https://site/")
    return mon, clock, entries, streams


def seconds_until(record_field: str, clock: Clock) -> float:
    return _ts(record_field) - clock.now


# ---------- verificări regulate ----------

def test_ok_check_schedules_next_within_jitter():
    mon, clock, (e,), st = make()
    rec = st.get(e.key)
    assert mon.on_check(rec, e, ST_OK) == "ok"
    wait = seconds_until(rec.next_check, clock)
    assert 15 * 60 * 0.89 <= wait <= 15 * 60 * 1.11          # 15 min ±10%


def test_per_channel_interval_and_off():
    mon, clock, (e,), st = make(recheck_min=5)
    rec = st.get(e.key)
    mon.on_check(rec, e, ST_OK)
    assert 5 * 60 * 0.89 <= seconds_until(rec.next_check, clock) <= 5 * 60 * 1.11

    e.recheck_min = RECHECK_OFF
    assert mon.interval_s(e) is None
    assert mon.on_check(rec, e, ST_DEAD) == "off"
    assert mon.due_checks([e], st) == []
    assert mon.status_text(rec, e) == "oprit"


def test_first_checks_are_spread_not_simultaneous():
    mon, clock, entries, st = make(n=40)
    assert len(mon.due_checks(entries, st)) < 40, "nu toate 40 pornesc deodată la prima verificare"
    stamps = sorted(_ts(st.get(e.key).next_check) - clock.now for e in entries)
    assert stamps[0] >= 0 and stamps[-1] <= 600
    assert stamps[-1] - stamps[0] > 120, "primele verificări trebuie împrăștiate în timp"
    clock.advance(601)
    assert len(mon.due_checks(entries, st, limit=100)) == 40   # peste 10 min toate sunt datorate


def test_due_checks_skip_disabled_excluded_and_in_outage():
    mon, clock, entries, st = make(n=4)
    for e in entries:
        st.get(e.key).next_check = _iso(T0 - 10)
    entries[0].enabled = False
    st.get("c2").refresh_due = _iso(T0)          # în reîmprospătare
    assert mon.due_checks(entries, st, exclude={"c1"}) == ["c3"]


# ---------- avarie și reîncercări ----------

def test_dead_stream_starts_outage_with_immediate_first_attempt():
    mon, clock, (e,), st = make()
    rec = st.get(e.key)
    assert mon.on_check(rec, e, ST_DEAD) == "outage"
    assert mon.pick_refresh([e], st) == e.key                  # prima încercare: imediat


def test_three_attempts_spaced_60_to_120_seconds_then_give_up():
    """Exact regula cerută: max 3 reîmprospătări, la 1-2 minute aleatoriu una de alta."""
    mon, clock, (e,), st = make()
    rec = st.get(e.key)
    mon.on_check(rec, e, ST_DEAD)

    gaps = []
    for attempt in (1, 2, 3):
        key = mon.pick_refresh([e], st)
        assert key == e.key, f"încercarea {attempt} trebuie să fie permisă"
        mon.mark_capture_started(key, rec)
        assert rec.attempts == attempt
        outcome = mon.on_capture_result(key, rec, e, captured=False, reason="nu a apărut niciun manifest")
        if attempt < 3:
            assert outcome == "retry"
            delay = seconds_until(rec.refresh_due, clock)
            assert 60 <= delay <= 120, delay
            gaps.append(delay)
            assert mon.pick_refresh([e], st) is None, "nu se reîncearcă înainte de termen"
            clock.advance(delay + 1)
            clock.advance(61)                                   # și pauza generală dintre capturi
        else:
            assert outcome == "giveup"

    assert len(gaps) == 2
    assert rec.attempts == 0 and rec.refresh_due == "" and rec.giveups == 1
    assert mon.pick_refresh([e], st) is None, "după 3 încercări nu mai încearcă"


def test_successful_capture_then_ok_verification_clears_outage():
    mon, clock, (e,), st = make()
    rec = st.get(e.key)
    mon.on_check(rec, e, ST_DEAD)
    key = mon.pick_refresh([e], st)
    mon.mark_capture_started(key, rec)
    assert mon.on_capture_result(key, rec, e, captured=True) == "captured"
    assert mon.on_check(rec, e, ST_OK) == "ok"
    assert (rec.attempts, rec.giveups, rec.refresh_due) == (0, 0, "")
    assert seconds_until(rec.next_check, clock) > 600


def test_capture_found_url_but_still_dead_counts_as_failed_attempt():
    mon, clock, (e,), st = make()
    rec = st.get(e.key)
    mon.on_check(rec, e, ST_DEAD)
    key = mon.pick_refresh([e], st)
    mon.mark_capture_started(key, rec)
    mon.on_capture_result(key, rec, e, captured=True)
    assert mon.on_check(rec, e, ST_DEAD) == "retry"            # verificarea de după captură a eșuat
    assert rec.attempts == 1 and 60 <= seconds_until(rec.refresh_due, clock) <= 120


def test_backoff_doubles_after_each_give_up_and_is_capped():
    mon, clock, (e,), st = make(MonitorPolicy(interval_min=15, max_attempts=1, backoff_cap_h=2))
    rec = st.get(e.key)
    waits = []
    for _round in range(4):
        mon.on_check(rec, e, ST_DEAD)
        clock.advance(500)
        key = mon.pick_refresh([e], st)
        mon.mark_capture_started(key, rec)
        assert mon.on_capture_result(key, rec, e, captured=False, reason="x") == "giveup"
        waits.append(seconds_until(rec.next_check, clock))
        clock.advance(waits[-1] + 1)
    assert waits[0] == pytest.approx(30 * 60, rel=0.12)         # 15 min × 2
    assert waits[1] == pytest.approx(60 * 60, rel=0.12)         # × 4
    assert waits[2] == pytest.approx(2 * 3600, rel=0.12)        # plafon 2 h
    assert waits[3] == pytest.approx(2 * 3600, rel=0.12)        # rămâne la plafon
    assert rec.giveups == 4


def test_no_embed_url_gives_up_without_capture():
    mon, clock, (e,), st = make()
    e.embed_url = ""
    assert mon.on_check(st.get(e.key), e, ST_DEAD) == "giveup"
    assert mon.pick_refresh([e], st) is None


def test_network_errors_do_not_trigger_captures_until_three_in_a_row():
    mon, clock, (e,), st = make()
    rec = st.get(e.key)
    assert mon.on_check(rec, e, ST_ERROR) == "network"
    assert mon.on_check(rec, e, ST_ERROR) == "network"
    assert rec.refresh_due == "" and 60 <= seconds_until(rec.next_check, clock) <= 120
    assert mon.on_check(rec, e, ST_ERROR) == "outage"           # a treia: tratat ca mort
    # o pană scurtă dispare dacă între timp revine
    mon2, _c, (e2,), st2 = make()
    r2 = st2.get(e2.key)
    mon2.on_check(r2, e2, ST_ERROR)
    mon2.on_check(r2, e2, ST_OK)
    assert r2.errors == 0


def test_manual_check_during_capture_is_ignored():
    mon, clock, (e,), st = make()
    rec = st.get(e.key)
    mon.on_check(rec, e, ST_DEAD)
    key = mon.pick_refresh([e], st)
    mon.mark_capture_started(key, rec)
    before = (rec.attempts, rec.refresh_due)
    assert mon.on_check(rec, e, ST_DEAD) == "busy"
    assert (rec.attempts, rec.refresh_due) == before
    mon2, _c, (e2,), st2 = make()                               # check duplicat cât așteaptă reîncercarea
    r2 = st2.get(e2.key)
    mon2.on_check(r2, e2, ST_DEAD)
    assert mon2.on_check(r2, e2, ST_DEAD) == "pending"


# ---------- măsuri anti-bot ----------

def test_captures_are_staggered_with_random_gap():
    mon, clock, entries, st = make(MonitorPolicy(gap_min_s=20, gap_max_s=60), n=3)
    for e in entries:
        mon.on_check(st.get(e.key), e, ST_DEAD)
    first = mon.pick_refresh(entries, st, max_inflight=3)
    assert first
    mon.mark_capture_started(first, st.get(first))
    assert mon.pick_refresh(entries, st, max_inflight=3) is None, "nu pornesc în rafală"
    clock.advance(19)
    assert mon.pick_refresh(entries, st, max_inflight=3) is None
    clock.advance(42)                                           # 61 s > gap maxim
    assert mon.pick_refresh(entries, st, max_inflight=3) is not None


def test_retry_delay_is_random_across_runs_not_a_constant():
    delays = set()
    for seed in range(8):
        clock = Clock()
        mon = Monitor(lambda: MonitorPolicy(), clock, random.Random(seed))
        e = CatalogEntry(key="k", source_label="K", label="K", embed_url="https://s/c.html")
        rec = StreamRecord(url="http://x/y.m3u8")
        mon.on_check(rec, e, ST_DEAD)
        mon.mark_capture_started("k", rec)
        mon.on_capture_result("k", rec, e, captured=False, reason="x")
        d = _ts(rec.refresh_due) - clock.now
        assert 60 <= d <= 120
        delays.add(round(d))
    assert len(delays) >= 5, "pauza dintre încercări trebuie să fie aleatorie, nu fixă"


def test_gap_is_random_not_constant():
    gaps = set()
    for seed in range(6):
        clock = Clock()
        mon = Monitor(lambda: MonitorPolicy(), clock, random.Random(seed))
        rec = StreamRecord(url="http://x/y.m3u8")
        mon.mark_capture_started("k", rec)
        gaps.add(round(mon._gap, 1))
        assert 20 <= mon._gap <= 60
    assert len(gaps) > 3


def test_only_max_inflight_captures_at_once():
    mon, clock, entries, st = make(MonitorPolicy(gap_min_s=3, gap_max_s=3), n=3)
    for e in entries:
        mon.on_check(st.get(e.key), e, ST_DEAD)
    k1 = mon.pick_refresh(entries, st, max_inflight=1)
    mon.mark_capture_started(k1, st.get(k1))
    clock.advance(10)
    assert mon.pick_refresh(entries, st, max_inflight=1) is None
    mon.on_capture_result(k1, st.get(k1), entries[0], captured=True)
    assert mon.pick_refresh(entries, st, max_inflight=1) is not None


def test_hourly_budget_caps_captures():
    pol = MonitorPolicy(max_captures_per_hour=3, gap_min_s=3, gap_max_s=3, max_attempts=99)
    mon, clock, (e,), st = make(pol)
    rec = st.get(e.key)
    for _i in range(3):
        rec.refresh_due = _iso(clock.now)
        clock.advance(10)
        key = mon.pick_refresh([e], st)
        assert key
        mon.mark_capture_started(key, rec)
        mon.on_capture_result(key, rec, e, captured=True)
    rec.refresh_due = _iso(clock.now)
    clock.advance(10)
    assert mon.pick_refresh([e], st) is None, "plafonul pe oră s-a atins"
    clock.advance(3600)
    rec.refresh_due = _iso(clock.now)
    assert mon.pick_refresh([e], st) == e.key, "după o oră bugetul se reface"


def test_breaker_pauses_all_captures_after_consecutive_failures():
    pol = MonitorPolicy(breaker_failures=4, breaker_pause_min=15, gap_min_s=3, gap_max_s=3, max_attempts=99)
    mon, clock, entries, st = make(pol, n=6)
    for e in entries:
        mon.on_check(st.get(e.key), e, ST_DEAD)
    for _i in range(4):
        clock.advance(5)
        key = mon.pick_refresh(entries, st)
        assert key
        mon.mark_capture_started(key, st.get(key))
        mon.on_capture_result(key, st.get(key), next(x for x in entries if x.key == key),
                              captured=False, reason="timp depășit (45 s)")
    clock.advance(5)
    assert mon.pause_remaining() > 14 * 60
    assert mon.pick_refresh(entries, st) is None, "pauza generală: nicio captură"
    clock.advance(15 * 60)
    assert mon.pick_refresh(entries, st) is not None


def test_success_resets_failure_streak():
    pol = MonitorPolicy(breaker_failures=3, gap_min_s=3, gap_max_s=3, max_attempts=99)
    mon, clock, entries, st = make(pol, n=2)
    for e in entries:
        mon.on_check(st.get(e.key), e, ST_DEAD)
    for captured in (False, False, True, False, False):          # nu 3 eșecuri la rând
        clock.advance(10)
        for e in entries:
            st.get(e.key).refresh_due = _iso(clock.now)
        key = mon.pick_refresh(entries, st)
        mon.mark_capture_started(key, st.get(key))
        mon.on_capture_result(key, st.get(key), entries[0], captured=captured, reason="x")
    assert mon.pause_remaining() == 0


def test_antibot_signal_pauses_longer_immediately():
    mon, clock, (e,), st = make(MonitorPolicy(antibot_pause_min=30))
    rec = st.get(e.key)
    mon.on_check(rec, e, ST_DEAD)
    key = mon.pick_refresh([e], st)
    mon.mark_capture_started(key, rec)
    mon.on_capture_result(key, rec, e, captured=False, reason="anti-bot: HTTP 429 pe pagina principală")
    assert 29 * 60 < mon.pause_remaining() <= 30 * 60
    assert "anti-bot" in mon.pause_reason


def test_user_abort_does_not_count_as_failure():
    mon, clock, (e,), st = make()
    rec = st.get(e.key)
    mon.on_check(rec, e, ST_DEAD)
    key = mon.pick_refresh([e], st)
    mon.mark_capture_started(key, rec)
    mon.abort_capture(key, rec)
    assert mon.consecutive_failures == 0 and key not in mon.inflight
    assert rec.attempts == 0, "încercarea oprită de utilizator se restituie"
    assert mon.pick_refresh([e], st) is None, "pauza anti-bot dintre capturi se respectă și după oprire"
    clock.advance(61)
    assert mon.pick_refresh([e], st) == key, "la reactivare reia de unde a rămas (nu rămâne blocat)"


# ---------- text pentru interfață / persistență ----------

def test_status_text_covers_every_state():
    mon, clock, (e,), st = make(MonitorPolicy(max_attempts=3))
    rec = st.get(e.key)
    assert mon.status_text(None, e) == "—"
    rec.next_check = _iso(T0 + 12 * 60)
    assert mon.status_text(rec, e) == "în 12 min"
    rec.next_check = _iso(T0 - 5)
    assert mon.status_text(rec, e) == "acum"
    rec.refresh_due = _iso(T0 + 75)
    rec.attempts = 1
    assert mon.status_text(rec, e) == "reîncercare 2/3 în 75 s"
    mon.inflight.add(e.key)
    assert mon.status_text(rec, e) == "captură 1/3…"
    mon.inflight.clear()
    rec.refresh_due = ""
    rec.attempts = 0
    rec.giveups = 2
    rec.status = ST_DEAD
    rec.next_check = _iso(T0 + 2 * 3600 + 300)
    assert mon.status_text(rec, e) == "cedat · reverific în 2 h 5 min"


def test_format_wait():
    assert [format_wait(s) for s in (5, 89, 120, 3600, 7500)] == ["5 s", "89 s", "2 min", "60 min", "2 h 5 min"]


def test_scheduling_state_survives_json_roundtrip_and_new_url(tmp_path):
    st = StreamStore(tmp_path / "s.json", tmp_path / "none.json")
    st.load()
    st.set_found("a", "http://h/1.m3u8", "r")
    rec = st.get("a")
    rec.attempts, rec.giveups, rec.errors = 2, 3, 1
    rec.next_check, rec.refresh_due = _iso(T0), _iso(T0 + 60)
    st.save()
    st2 = StreamStore(tmp_path / "s.json", tmp_path / "none.json")
    st2.load()
    r2 = st2.get("a")
    assert (r2.attempts, r2.giveups, r2.errors) == (2, 3, 1)       # întregi rămân întregi (nu devin "")
    assert r2.next_check == rec.next_check and r2.refresh_due == rec.refresh_due
    st2.set_found("a", "http://h/NOU.m3u8", "r")                    # captură cu URL nou
    r3 = st2.get("a")
    assert r3.status == "unknown" and r3.url.endswith("NOU.m3u8")
    assert (r3.attempts, r3.giveups, r3.errors) == (2, 3, 1)        # planificarea NU se pierde
    assert r3.refresh_due == rec.refresh_due


def test_hand_edited_garbage_in_scheduling_fields_is_tolerated():
    bad = StreamRecord.from_dict({"url": "http://x/y.m3u8", "attempts": "abc", "giveups": -5,
                                  "errors": True, "next_check": 123, "refresh_due": None})
    assert (bad.attempts, bad.giveups, bad.errors) == (0, 0, 0)
    assert bad.next_check == "" and bad.refresh_due == ""
    e = CatalogEntry.from_dict({"label": "A", "recheck_min": "30"})
    assert e.recheck_min == 30
    assert CatalogEntry.from_dict({"label": "A", "recheck_min": -9}).recheck_min == RECHECK_OFF
    assert CatalogEntry.from_dict({"label": "A", "recheck_min": 10**9}).recheck_min == 7 * 24 * 60


def test_stale_mid_attempt_state_is_healed_after_a_crash():
    """Aplicația s-a închis în timpul unei încercări: attempts>0 dar nicio reîncercare programată."""
    mon, clock, (e,), st = make()
    rec = st.get(e.key)
    rec.attempts, rec.refresh_due = 2, ""
    assert mon.due_checks([e], st) == []
    assert mon.pick_refresh([e], st) == e.key, "canalul nu trebuie să rămână blocat pe veci"
    # dar o verificare în curs (exclude) nu se atinge
    rec.refresh_due = ""
    assert mon.due_checks([e], st, exclude={e.key}) == [] and rec.refresh_due == ""


def test_note_antibot_pauses_captures():
    mon, clock, (e,), st = make(MonitorPolicy(antibot_pause_min=30))
    mon.on_check(st.get(e.key), e, ST_DEAD)
    mon.note_antibot()
    assert mon.pick_refresh([e], st) is None and mon.pause_remaining() > 29 * 60


def test_parse_interval_text():
    assert parse_interval_text("") == 0 and parse_interval_text("  ") == 0
    assert parse_interval_text("off") == RECHECK_OFF == parse_interval_text("0") == parse_interval_text("Oprit")
    assert parse_interval_text("30") == 30 and parse_interval_text("7,5") == 7
    assert parse_interval_text("999999") == 7 * 24 * 60
    for bad in ("abc", "0.5", "-3"):
        with pytest.raises(ValueError):
            parse_interval_text(bad)
