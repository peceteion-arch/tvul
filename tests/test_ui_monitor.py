"""Monitorizarea automată în interfața reală (Xvfb): ceas fals, verificări și Chrome înlocuite."""

import os
import tkinter as tk
from concurrent.futures import Future

import pytest

pytest.importorskip("tkinter")
if not os.environ.get("DISPLAY"):
    pytest.skip("necesită un display (rulează cu xvfb-run)", allow_module_level=True)

# fixturile aplicației reale (inclusiv `_helpers`, autouse) vin din testele de fum
from test_ui_smoke import FakeCapture, _helpers, _wait, app, tab  # noqa: F401

from tvtester.catalog.entries import RECHECK_DEFAULT, RECHECK_OFF, ST_DEAD, ST_OK
from tvtester.catalog.monitor import _iso, _ts
from tvtester.recheck import CheckResult
from tvtester.ui import monitor_driver as md

T0 = 1_800_000_000.0


class CountingCapture:
    """Înlocuiește browser.capture_stream; păstrează FIECARE apel (același canal poate fi cerut de 3 ori)."""

    def __init__(self):
        self.calls: list[tuple[str, float]] = []
        self.futures: list[Future] = []

    def __call__(self, url, timeout):
        future = Future()
        self.calls.append((url, timeout))
        self.futures.append(future)
        return future


class Clock:
    def __init__(self):
        self.now = T0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


@pytest.fixture
def mon(app, monkeypatch):
    """Monitorizare pornită, un singur canal supravegheat, ceas fals, rețea/Chrome false."""
    pl = tab(app, "PlaylistTab")
    clock = Clock()
    pl.driver.monitor.clock = clock
    app.browser_state = "ready"

    s = app.settings
    s.monitor_gap_min_s = s.monitor_gap_max_s = 3          # ritmul anti-bot e testat separat
    s.monitor_retry_min_s, s.monitor_retry_max_s = 60, 120
    s.monitor_max_attempts = 3
    s.monitor_interval_min = 15

    entry = next(e for e in app.catalog.entries if e.embed_url and app.streams.get(e.key))
    for other in app.catalog.entries:
        if other is not entry:
            other.recheck_min = RECHECK_OFF                  # doar `entry` e monitorizat
    record = app.streams.get(entry.key)
    record.next_check = _iso(T0 - 5)                         # datorat acum
    record.status = ST_OK

    results = {"status": ST_DEAD, "detail": "HTTP 404"}
    monkeypatch.setattr(md, "check_stream",
                        lambda u, r, t: CheckResult(results["status"], results["detail"], 1))
    fake = CountingCapture()
    app.browser.capture_stream = fake
    s.monitor_enabled = True
    return pl, entry, record, clock, fake, results


def step(app, pl, clock=None, seconds=0.0, pumps=1):
    """Un tick al pilotului + procesarea evenimentelor (fără să așteptăm 3 s reale)."""
    if clock is not None and seconds:
        clock.advance(seconds)
    for _ in range(pumps):
        pl.driver._harvest()
        pl.driver._schedule_checks()
        pl.driver._schedule_captures()
        app._pump()


def settle_check(app, pl):
    assert _wait(app, lambda: not pl.driver.checking), "verificarea HTTP trebuie să se termine"


def log(app):
    return app.log.text.get("1.0", tk.END)


# ---------- scenariul cerut: 3 încercări la 1-2 minute, apoi renunță ----------

def test_dead_stream_gets_exactly_three_refreshes_spaced_1_to_2_min_then_gives_up(app, mon):
    pl, entry, record, clock, fake, results = mon

    step(app, pl)                                   # verificarea datorată pornește
    settle_check(app, pl)
    assert record.status == ST_DEAD and record.refresh_due, "a pornit avaria"

    for attempt in (1, 2, 3):
        step(app, pl)                               # captura pornește (prima: imediat)
        assert len(fake.futures) == attempt, f"captura {attempt} trebuie pornită"
        assert record.attempts == attempt
        fake.futures[-1].set_result({"url": "", "referer": "", "reason": "nu a apărut niciun manifest"})
        step(app, pl)                               # strânge rezultatul eșuat
        if attempt < 3:
            delay = _ts(record.refresh_due) - clock.now
            assert 60 <= delay <= 120, delay        # regula cerută: 1-2 minute
            step(app, pl, clock, delay - 20, pumps=2)
            assert len(fake.futures) == attempt, "prea devreme: nu reîncearcă"
            step(app, pl, clock, 21)                # termenul a venit

    step(app, pl, clock, 400, pumps=3)              # după a treia: renunță, nu mai insistă
    assert len(fake.futures) == 3, "exact 3 reîmprospătări, nu mai multe"
    assert record.giveups == 1 and record.attempts == 0 and record.refresh_due == ""
    pl.update_monitor_column()
    text = log(app)
    assert "captura 3/3 a eșuat" in text and "Renunț pentru moment" in text
    assert pl.tree.set(entry.key, "monitor").startswith("cedat")


def test_capture_that_fixes_the_stream_ends_the_outage(app, mon):
    pl, entry, record, clock, fake, results = mon
    step(app, pl); settle_check(app, pl)
    step(app, pl)
    assert record.attempts == 1
    results.update(status=ST_OK, detail="ok")        # după captură streamul e bun
    fake.futures[-1].set_result(
        {"url": "http://cdn/NOU/index.m3u8", "referer": "https://canale-tv.net/", "reason": ""})
    step(app, pl)
    settle_check(app, pl)
    app._pump()
    record = app.streams.get(entry.key)       # set_found înlocuiește obiectul: reluăm referința
    assert record.url == "http://cdn/NOU/index.m3u8" and record.status == ST_OK
    assert (record.attempts, record.giveups, record.refresh_due) == (0, 0, "")
    assert _ts(record.next_check) - clock.now > 10 * 60            # următoarea verificare peste ~15 min
    assert "din nou funcțional" in log(app)


def test_antibot_pauses_all_captures_and_is_announced(app, mon):
    pl, entry, record, clock, fake, results = mon
    step(app, pl); settle_check(app, pl)
    step(app, pl)
    fake.futures[-1].set_result(
        {"url": "", "referer": "", "reason": "anti-bot: HTTP 429 pe pagina principală"})
    step(app, pl)
    assert pl.driver.monitor.pause_remaining() > 29 * 60
    step(app, pl, clock, 200, pumps=2)               # retry-ul e datorat, dar pauza generală ține
    assert len(fake.futures) == 1, "nicio captură nouă cât durează pauza anti-bot"
    assert "Capturi suspendate" in log(app) and "anti-bot" in log(app)
    step(app, pl, clock, 31 * 60)                    # pauza a trecut
    step(app, pl)
    assert len(fake.futures) == 2


def test_network_error_does_not_start_captures(app, mon):
    pl, entry, record, clock, fake, results = mon
    results.update(status="error", detail="rețea: timed out")
    step(app, pl); settle_check(app, pl)
    step(app, pl, pumps=2)
    assert fake.futures == [] and record.refresh_due == ""
    assert "Eroare de rețea" in log(app)


def test_disabling_monitor_mid_capture_cancels_tab_and_restores_attempt(app, mon):
    pl, entry, record, clock, fake, results = mon
    step(app, pl); settle_check(app, pl)
    step(app, pl)
    fut = fake.futures[-1]
    assert record.attempts == 1 and entry.key in pl.driver.slots
    pl.monitor_var.set(False)
    pl.toggle_monitor()
    assert fut.cancelled(), "oprirea anulează captura => tabul se închide"
    assert record.attempts == 0 and record.refresh_due, "încercarea se restituie, nu rămâne blocat"
    assert not pl.driver.running and pl.driver.slots == {}


def test_browser_stopping_cancels_automatic_captures(app, mon):
    pl, entry, record, clock, fake, results = mon
    step(app, pl); settle_check(app, pl)
    step(app, pl)
    fut = fake.futures[-1]
    pl.on_browser_state("stopped")
    assert fut.cancelled() and pl.driver.slots == {}


def test_manual_refresh_is_refused_while_an_automatic_capture_runs(app, mon, monkeypatch):
    from tvtester.ui.tabs import playlist as pl_mod
    pl, entry, record, clock, fake, results = mon
    step(app, pl); settle_check(app, pl)
    step(app, pl)
    shown = []
    monkeypatch.setattr(pl_mod.messagebox, "showinfo", lambda *a, **k: shown.append(a))
    pl.toggle_refresh()
    assert shown and pl._refresh is None


# ---------- intervale per canal și câmpuri editabile ----------

def test_per_channel_interval_dialog(app, monkeypatch):
    from tvtester.ui.tabs import playlist as pl_mod
    pl = tab(app, "PlaylistTab")
    a, b = app.catalog.entries[0], app.catalog.entries[1]
    pl.tree.selection_set(a.key, b.key)

    for answer, expected in (("5", 5), ("off", RECHECK_OFF), ("", RECHECK_DEFAULT), ("7,9", 7)):
        monkeypatch.setattr(pl_mod.simpledialog, "askstring", lambda *x, _a=answer, **k: _a)
        pl.edit_interval()
        assert a.recheck_min == b.recheck_min == expected, answer

    errors = []
    monkeypatch.setattr(pl_mod.messagebox, "showerror", lambda *x, **k: errors.append(x))
    monkeypatch.setattr(pl_mod.simpledialog, "askstring", lambda *x, **k: "abc")
    before = a.recheck_min
    pl.edit_interval()
    assert errors and a.recheck_min == before, "text invalid: nimic nu se schimbă"


def test_interval_change_reschedules_from_scratch(app, monkeypatch):
    from tvtester.ui.tabs import playlist as pl_mod
    pl = tab(app, "PlaylistTab")
    entry = next(e for e in app.catalog.entries if app.streams.get(e.key))
    record = app.streams.get(entry.key)
    record.attempts, record.giveups, record.refresh_due = 2, 3, _iso(T0)
    pl.tree.selection_set(entry.key)
    monkeypatch.setattr(pl_mod.simpledialog, "askstring", lambda *x, **k: "10")
    pl.edit_interval()
    assert (record.attempts, record.giveups, record.refresh_due) == (0, 0, "")
    assert record.next_check


def test_monitor_spinboxes_are_validated_clamped_and_saved(app):
    pl = tab(app, "PlaylistTab")
    v = pl._spin_vars
    v["monitor_interval_min"].set("30"); v["monitor_max_attempts"].set("9")
    v["monitor_retry_min_s"].set("200"); v["monitor_retry_max_s"].set("50")
    pl._save_monitor_options()
    s = app.settings
    assert s.monitor_interval_min == 30 and s.monitor_max_attempts == 5          # 9 -> maxim 5
    assert s.monitor_retry_min_s == 200 and s.monitor_retry_max_s == 200          # max nu poate fi < min
    assert v["monitor_retry_max_s"].get() == "200"                                # câmpul se corectează
    v["monitor_interval_min"].set("abc"); pl._save_monitor_options()
    assert s.monitor_interval_min == 30 and v["monitor_interval_min"].get() == "30"


def test_monitor_column_shows_countdown_only_when_enabled(app):
    pl = tab(app, "PlaylistTab")
    entry = next(e for e in app.catalog.entries if app.streams.get(e.key))
    pl.update_monitor_column()
    assert pl.tree.set(entry.key, "monitor") == ""                # oprit: coloana e goală
    entry.recheck_min = 5
    pl.update_monitor_column()
    assert pl.tree.set(entry.key, "monitor") == "la 5 min"        # interval propriu vizibil și când e oprit
    entry.recheck_min = RECHECK_OFF
    pl.update_monitor_column()
    assert pl.tree.set(entry.key, "monitor") == "oprit"


def test_manual_refresh_stops_on_antibot_and_pauses_monitor(app, monkeypatch):
    from tvtester.ui.tabs import playlist as pl_mod
    pl = tab(app, "PlaylistTab")
    app.browser_state = "ready"
    dead = [e for e in app.catalog.entries if e.embed_url and app.streams.get(e.key)][:4]
    for e in dead:
        app.streams.apply_check(e.key, "dead", "t")
    for e in app.catalog.entries:
        if e not in dead:
            e.enabled = False
    fake = FakeCapture()
    app.browser.capture_stream = fake
    monkeypatch.setattr(pl_mod.messagebox, "askyesno", lambda *a, **k: True)
    monkeypatch.setattr(pl_mod, "MANUAL_STAGGER_S", (0.0, 0.0))
    app.settings.refresh_parallel = 1
    pl.parallel_var.set("1")
    pl.toggle_refresh()
    assert _wait(app, lambda: len(fake.futures) == 1)
    fake.finish(dead[0].embed_url, found=False, reason="anti-bot: HTTP 429 pe pagina principală")
    assert _wait(app, lambda: pl._refresh is None), "anti-bot oprește tot"
    assert len(fake.futures) == 1, "nu mai pornește niciun alt tab"
    assert "anti-bot" in log(app).lower()
    assert pl.driver.monitor.pause_remaining() > 29 * 60


def test_manual_refresh_staggers_tab_starts(app, monkeypatch):
    from tvtester.ui.tabs import playlist as pl_mod
    pl = tab(app, "PlaylistTab")
    app.browser_state = "ready"
    dead = [e for e in app.catalog.entries if e.embed_url and app.streams.get(e.key)][:4]
    for e in dead:
        app.streams.apply_check(e.key, "dead", "t")
    for e in app.catalog.entries:
        if e not in dead:
            e.enabled = False
    fake = FakeCapture()
    app.browser.capture_stream = fake
    monkeypatch.setattr(pl_mod.messagebox, "askyesno", lambda *a, **k: True)
    monkeypatch.setattr(pl_mod, "MANUAL_STAGGER_S", (30.0, 30.0))
    pl.parallel_var.set("3")
    pl.toggle_refresh()
    assert _wait(app, lambda: len(fake.futures) >= 1)
    for _ in range(10):
        app._pump()
    assert len(fake.futures) == 1, "cu 3 sloturi libere, taburile tot nu pornesc în rafală"
    pl.toggle_refresh()
