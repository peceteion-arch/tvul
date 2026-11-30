"""Tabul TvTun + pauza orară în antet (aplicația reală sub Xvfb; Chrome și rețeaua sunt false)."""

import json
import os
import tkinter as tk
from concurrent.futures import Future
from datetime import datetime

import pytest

pytest.importorskip("tkinter")
if not os.environ.get("DISPLAY"):
    pytest.skip("necesită un display (rulează cu xvfb-run)", allow_module_level=True)

from test_ui_smoke import _helpers, _wait, app, tab  # noqa: F401

from tvtester.catalog.entries import RECHECK_OFF, ST_DEAD, ST_OK
from tvtester.catalog.monitor import _iso, _ts
from tvtester.catalog.tvtun_store import TvTunStore
from tvtester.recheck import CheckResult
from tvtester.settings import Settings
from tvtester.ui import tvtun_driver as td

ORIGINAL_SETTINGS_SAVE = Settings.save          # înainte ca fixture-ul `app` să-l neutralizeze
T0 = datetime(2026, 11, 27, 12, 0).timestamp()  # prânz: în afara oricărei pauze de noapte
NIGHT_3AM = datetime(2026, 11, 27, 3, 0).timestamp()


class Clock:
    def __init__(self, ts=T0):
        self.now = ts

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class FakeScans:
    """Înlocuiește browser.scan_tvtun_tab; păstrează fiecare apel și futures-ul lui."""

    def __init__(self):
        self.calls = []
        self.futures = []

    def __call__(self, url, timeout, resolve_ids=(), resolve_first=0):
        future = Future()
        self.calls.append({"url": url, "timeout": timeout, "ids": tuple(resolve_ids), "first": resolve_first})
        self.futures.append(future)
        return future

    def finish(self, index=-1, **result):
        base = {"reason": "", "channel_name": "", "mode": "", "now_title": "", "now_time": "",
                "live_url": "", "live_referer": "", "vod": []}
        base.update(result)
        self.futures[index].set_result(base)


LIVE_OK = dict(mode="LIVE", channel_name="Digi Test", now_title="Jurnal", now_time="20:00",
               live_url="http://cdn/live/index.m3u8", live_referer="https://tvtun.com/")
VOD_OK = dict(mode="VOD", channel_name="Filme Test", vod=[
    {"prog_id": "1", "time_str": "20:00", "title": "Film 1", "stream_url": "", "referer": ""},
    {"prog_id": "2", "time_str": "21:00", "title": "Film 2", "stream_url": "", "referer": ""}])
LINK = "https://tvtun.com/canal/?url=filme-test"


@pytest.fixture
def tv(app, monkeypatch):
    tab_ = tab(app, "TvTunTab")
    clock = Clock()
    tab_.driver.monitor.clock = clock
    app.browser_state = "ready"
    s = app.settings
    s.monitor_gap_min_s = s.monitor_gap_max_s = 3
    s.monitor_retry_min_s, s.monitor_retry_max_s = 60, 120
    s.monitor_max_attempts = 3
    s.tvtun_interval_min = 60
    s.quiet_enabled = False
    check = {"status": ST_OK, "detail": "ok"}
    monkeypatch.setattr(td, "check_stream", lambda u, r, t: CheckResult(check["status"], check["detail"], 1))
    monkeypatch.setattr(td, "MANUAL_STAGGER_S", (0.0, 0.0))
    fake = FakeScans()
    app.browser.scan_tvtun_tab = fake
    return tab_, clock, fake, check


def add_entry(tv_tab, url, **kw):
    """Ca `add_links` din interfață: adaugă în stoc și reîmprospătează tabelul."""
    entry = tv_tab.app.tvtun.add(url, **kw)
    tv_tab.refresh_tree()
    return entry


def step(app, tv_tab, clock=None, seconds=0.0, pumps=1):
    if clock is not None and seconds:
        clock.advance(seconds)
    for _ in range(pumps):
        d = tv_tab.driver
        d._harvest()
        d._drain_checks()
        d._start_manual()
        if d.enabled:
            d._schedule_checks()
            d._schedule_scans()
        app._pump()


def settle_checks(app, tv_tab):
    assert _wait(app, lambda: not tv_tab.driver.checking or (tv_tab.driver._drain_checks() or not tv_tab.driver.checking))


def log(app):
    return app.log.text.get("1.0", tk.END)


def disk(app):
    return json.loads(app.tvtun.path.read_text(encoding="utf-8"))["channels"]


# ---------- adăugare (+) și persistență ----------

def test_add_links_validates_dedupes_and_persists_immediately(app, tv):
    tv_tab, clock, fake, check = tv
    report = tv_tab.add_links(
        f"{LINK}\n  \nhttps://TVTUN.com/canal?url=filme-test#x\nftp://nu.e/http\nnu e link\n"
        "https://tvtun.com/canal/?url=digi", recheck_min=30, resolve_first=2, scan_now=False)
    assert [e.key for e in report["added"]] == ["filme-test", "digi"]
    assert report["duplicates"] == 1 and report["invalid"] == ["ftp://nu.e/http", "nu e link"]
    rows = disk(app)                                              # pe disc, înainte de orice închidere
    assert [r["key"] for r in rows] == ["filme-test", "digi"]
    assert rows[0]["recheck_min"] == 30 and rows[0]["resolve_first"] == 2
    assert len(tv_tab.tree.get_children()) == 2


def test_links_survive_an_app_restart(app, tv):
    tv_tab, *_ = tv
    tv_tab.add_links(LINK, recheck_min=15, scan_now=False)
    again = TvTunStore(app.tvtun.path)
    again.load()
    assert [(e.key, e.url, e.recheck_min) for e in again.entries] == [("filme-test", LINK, 15)]


def test_add_with_scan_now_queues_a_manual_scan(app, tv):
    tv_tab, clock, fake, check = tv
    tv_tab.add_links(LINK, scan_now=True)
    assert tv_tab.driver.manual_queue == [("filme-test", ())]
    step(app, tv_tab)
    assert len(fake.calls) == 1 and fake.calls[0]["url"] == LINK


def test_remove_cancels_scan_and_deletes_from_disk(app, tv, monkeypatch):
    from tvtester.ui.tabs import tvtun as tab_mod
    tv_tab, clock, fake, check = tv
    tv_tab.add_links(LINK, scan_now=True)
    step(app, tv_tab)
    monkeypatch.setattr(tab_mod.messagebox, "askyesno", lambda *a, **k: True)
    tv_tab.tree.selection_set("filme-test")
    tv_tab.remove_selected()
    assert fake.futures[0].cancelled(), "ștergerea oprește scanarea (tabul se închide)"
    assert disk(app) == [] and tv_tab.driver.slots == {} and tv_tab.tree.get_children() == ()


# ---------- scanare manuală ----------

def test_manual_live_scan_updates_entry_and_verifies_stream(app, tv):
    tv_tab, clock, fake, check = tv
    entry = add_entry(tv_tab, LINK)
    tv_tab.driver.scan_now([entry.key])
    step(app, tv_tab)
    fake.finish(**LIVE_OK)
    step(app, tv_tab, pumps=2)
    assert _wait(app, lambda: (step(app, tv_tab) or entry.status == ST_OK))
    assert (entry.name, entry.mode, entry.live_url) == ("Digi Test", "LIVE", "http://cdn/live/index.m3u8")
    assert entry.now_title == "Jurnal" and entry.last_scan
    assert "✓ LIVE funcționează" in tv_tab.tree.set(entry.key, "result")
    assert tv_tab.tree.set(entry.key, "name") == "Digi Test"


def test_manual_vod_scan_lists_programmes_and_resolve_requests_only_selected(app, tv):
    tv_tab, clock, fake, check = tv
    entry = add_entry(tv_tab, LINK)
    tv_tab.driver.scan_now([entry.key])
    step(app, tv_tab)
    fake.finish(**VOD_OK)
    step(app, tv_tab, pumps=2)
    assert [i.title for i in entry.items] == ["Film 1", "Film 2"]
    assert "2 programe (0 cu stream)" in tv_tab.tree.set(entry.key, "result")

    tv_tab.tree.selection_set(entry.key)
    app._pump()
    assert tv_tab.items_tree.get_children() == ("1", "2")                 # lista de jos
    tv_tab.items_tree.selection_set("2")
    tv_tab.resolve_selected()
    step(app, tv_tab, pumps=2)
    assert fake.calls[-1]["ids"] == ("2",), "rezolvă doar programul selectat"
    resolved = [dict(v, stream_url="https://cdn/vod/2.m3u8", referer="R") if v["prog_id"] == "2" else v
                for v in VOD_OK["vod"]]
    fake.finish(**dict(VOD_OK, vod=resolved))
    step(app, tv_tab, pumps=2)
    assert [bool(i.stream_url) for i in entry.items] == [False, True]
    assert "1 cu stream" in tv_tab.tree.set(entry.key, "result")


def test_manual_scan_ignores_quiet_hours_and_disabled_monitor(app, tv):
    tv_tab, clock, fake, check = tv
    clock.now = NIGHT_3AM
    app.settings.quiet_enabled, app.settings.quiet_start, app.settings.quiet_end = True, "00:00", "06:00"
    app.settings.tvtun_monitor_enabled = False
    entry = add_entry(tv_tab, LINK)
    tv_tab.driver.scan_now([entry.key])
    step(app, tv_tab)
    assert len(fake.calls) == 1, "ce pornești tu manual rulează oricând"


def test_manual_scans_run_one_tab_at_a_time(app, tv):
    tv_tab, clock, fake, check = tv
    keys = [add_entry(tv_tab, f"https://tvtun.com/canal/?url=c{i}").key for i in range(3)]
    tv_tab.driver.scan_now(keys)
    step(app, tv_tab, pumps=3)
    assert len(fake.calls) == 1, "un singur tab odată"
    fake.finish(**LIVE_OK)
    step(app, tv_tab, pumps=2)
    assert len(fake.calls) == 2


def test_stop_scans_cancels_everything_and_clears_queue(app, tv):
    tv_tab, clock, fake, check = tv
    keys = [add_entry(tv_tab, f"https://tvtun.com/canal/?url=c{i}").key for i in range(3)]
    tv_tab.driver.scan_now(keys)
    step(app, tv_tab)
    tv_tab.stop_scans()
    assert fake.futures[0].cancelled() and tv_tab.driver.manual_queue == [] and tv_tab.driver.slots == {}


# ---------- scanare programată ----------

def test_scheduled_scan_fails_three_times_spaced_then_gives_up(app, tv):
    tv_tab, clock, fake, check = tv
    app.settings.tvtun_monitor_enabled = True
    entry = add_entry(tv_tab, LINK)
    entry.next_check = _iso(T0 - 5)

    for attempt in (1, 2, 3):
        step(app, tv_tab)
        assert len(fake.calls) == attempt and entry.attempts == attempt
        assert tv_tab.driver.slots[entry.key].manual is False
        fake.finish(reason="nu a apărut niciun manifest", mode="LIVE")
        step(app, tv_tab)
        if attempt < 3:
            delay = _ts(entry.refresh_due) - clock.now
            assert 60 <= delay <= 120, delay                    # 1-2 minute aleatoriu
            step(app, tv_tab, clock, delay - 20, pumps=2)
            assert len(fake.calls) == attempt, "prea devreme"
            step(app, tv_tab, clock, 21)

    step(app, tv_tab, clock, 400, pumps=3)
    assert len(fake.calls) == 3 and entry.giveups == 1 and entry.attempts == 0
    assert "scanarea 3/3 a eșuat" in log(app) and "Renunț pentru moment" in log(app)
    assert tv_tab.driver.dirty, "starea planificării e marcată pentru salvare"
    tv_tab.driver.flush(force=True)
    assert disk(app)[0]["giveups"] == 1 and disk(app)[0]["next_check"], "și ajunge pe disc la flush"


def test_scheduled_vod_success_reschedules_by_the_interval(app, tv):
    tv_tab, clock, fake, check = tv
    app.settings.tvtun_monitor_enabled = True
    entry = add_entry(tv_tab, LINK, recheck_min=20)
    entry.next_check = _iso(T0 - 5)
    step(app, tv_tab)
    fake.finish(**VOD_OK)
    step(app, tv_tab, pumps=2)
    assert entry.mode == "VOD" and entry.status == ST_OK and entry.attempts == 0
    assert 20 * 60 * 0.85 < _ts(entry.next_check) - clock.now < 20 * 60 * 1.15
    step(app, tv_tab, clock, 600, pumps=2)
    assert len(fake.calls) == 1, "nu rescanează înainte de interval"
    step(app, tv_tab, clock, 700, pumps=2)
    assert len(fake.calls) == 2


def test_scheduled_live_channel_with_working_stream_is_only_http_checked(app, tv):
    tv_tab, clock, fake, check = tv
    app.settings.tvtun_monitor_enabled = True
    entry = add_entry(tv_tab, LINK)
    entry.apply_scan(LIVE_OK)
    entry.next_check = _iso(T0 - 5)
    step(app, tv_tab)
    assert _wait(app, lambda: (step(app, tv_tab) or entry.status == ST_OK and entry.last_check))
    assert fake.calls == [], "un stream LIVE bun nu pornește niciun tab"


def test_scheduled_live_dead_stream_triggers_rescan(app, tv):
    tv_tab, clock, fake, check = tv
    app.settings.tvtun_monitor_enabled = True
    check.update(status=ST_DEAD, detail="HTTP 404")
    entry = add_entry(tv_tab, LINK)
    entry.apply_scan(LIVE_OK)
    entry.next_check = _iso(T0 - 5)
    assert _wait(app, lambda: (step(app, tv_tab) or len(fake.calls) >= 1)), "stream mort => scanare nouă"
    assert "nu mai merge" in log(app)


def test_scheduled_scans_respect_per_channel_off(app, tv):
    tv_tab, clock, fake, check = tv
    app.settings.tvtun_monitor_enabled = True
    entry = add_entry(tv_tab, LINK, recheck_min=RECHECK_OFF)
    entry.next_check = _iso(T0 - 5)
    step(app, tv_tab, pumps=3)
    assert fake.calls == [] and tv_tab.tree.set(entry.key, "interval") == "oprit"


# ---------- pauza orară ----------

def test_no_scheduled_scan_during_quiet_hours_then_resumes(app, tv):
    tv_tab, clock, fake, check = tv
    clock.now = NIGHT_3AM
    s = app.settings
    s.tvtun_monitor_enabled = True
    s.quiet_enabled, s.quiet_start, s.quiet_end = True, "00:00", "06:00"
    entry = add_entry(tv_tab, LINK)
    entry.next_check = _iso(NIGHT_3AM - 3600)
    step(app, tv_tab, pumps=3)
    assert fake.calls == [], "nimic automat noaptea"
    assert "pauză orară până la 06:00" in tv_tab.tree.set(entry.key, "next")
    assert "pauză orară până la 06:00" in tv_tab.driver.summary()

    clock.now = datetime(2026, 11, 27, 6, 0).timestamp()
    step(app, tv_tab, pumps=2)
    assert len(fake.calls) == 1, "la 06:00 reia"


def test_quiet_hours_also_stop_the_catalog_monitor(app, tv):
    """Aceeași pauză se aplică și canalelor din Playlist (canale-tv)."""
    pl = tab(app, "PlaylistTab")
    clock = Clock(NIGHT_3AM)
    pl.driver.monitor.clock = clock
    s = app.settings
    s.quiet_enabled, s.quiet_start, s.quiet_end = True, "00:00", "06:00"
    entry = next(e for e in app.catalog.entries if e.embed_url and app.streams.get(e.key))
    rec = app.streams.get(entry.key)
    rec.next_check, rec.refresh_due = _iso(NIGHT_3AM - 600), _iso(NIGHT_3AM - 300)
    assert pl.driver.monitor.due_checks(app.catalog.entries, app.streams) == []
    assert pl.driver.monitor.pick_refresh(app.catalog.entries, app.streams) is None
    assert "pauză orară până la 06:00" in pl.driver.summary() or pl.driver.monitor.is_quiet()


# ---------- scanare: protecții ----------

def test_antibot_on_scheduled_scan_pauses_scans(app, tv):
    tv_tab, clock, fake, check = tv
    app.settings.tvtun_monitor_enabled = True
    entry = add_entry(tv_tab, LINK)
    entry.next_check = _iso(T0 - 5)
    step(app, tv_tab)
    fake.finish(reason="anti-bot: HTTP 429 pe pagina principală")
    step(app, tv_tab)
    assert tv_tab.driver.monitor.pause_remaining() > 29 * 60
    step(app, tv_tab, clock, 200, pumps=2)
    assert len(fake.calls) == 1 and "Scanări TvTun suspendate" in log(app)


def test_antibot_on_manual_scan_pauses_automatic_ones(app, tv):
    tv_tab, clock, fake, check = tv
    entry = add_entry(tv_tab, LINK)
    tv_tab.driver.scan_now([entry.key])
    step(app, tv_tab)
    fake.finish(reason="anti-bot: pagină de verificare («Just a moment...»)")
    step(app, tv_tab, pumps=2)
    assert tv_tab.driver.monitor.pause_remaining() > 29 * 60 and "anti-bot" in log(app).lower()


def test_scan_timeout_scales_with_requested_resolutions(app, tv):
    tv_tab, clock, fake, check = tv
    entry = add_entry(tv_tab, LINK, resolve_first=4)
    tv_tab.driver.scan_now([entry.key], resolve_ids=("7", "8"))
    step(app, tv_tab)
    call = fake.calls[0]
    assert call["first"] == 4 and call["ids"] == ("7", "8")
    assert call["timeout"] == 60 + 12 * 6                                  # 6 programe de rezolvat


def test_browser_stop_cancels_scans(app, tv):
    tv_tab, clock, fake, check = tv
    entry = add_entry(tv_tab, LINK)
    tv_tab.driver.scan_now([entry.key])
    step(app, tv_tab)
    tv_tab.on_browser_state("stopped")
    assert fake.futures[0].cancelled() and tv_tab.driver.slots == {}


# ---------- opțiuni ----------

def test_options_apply_interval_and_resolve_and_reschedule(app, tv):
    tv_tab, clock, fake, check = tv
    entry = add_entry(tv_tab, LINK)
    entry.attempts, entry.giveups = 2, 3
    tv_tab.apply_options([entry], 25, 5)
    assert (entry.recheck_min, entry.resolve_first, entry.attempts, entry.giveups) == (25, 5, 0, 0)
    assert disk(app)[0]["recheck_min"] == 25 and disk(app)[0]["resolve_first"] == 5
    assert tv_tab.tree.set(entry.key, "interval") == "25 min"


def test_default_interval_spinbox_is_validated_and_saved(app, tv):
    tv_tab, *_ = tv
    tv_tab.interval_var.set("90"); tv_tab._save_options()
    assert app.settings.tvtun_interval_min == 90
    tv_tab.interval_var.set("abc"); tv_tab._save_options()
    assert app.settings.tvtun_interval_min == 90 and tv_tab.interval_var.get() == "90"
    tv_tab.interval_var.set("0"); tv_tab._save_options()
    assert app.settings.tvtun_interval_min == 1


# ---------- pauza orară în antet + salvarea la închidere ----------

def test_quiet_header_validates_saves_and_shows_badge(app, monkeypatch):
    monkeypatch.setattr(Settings, "save", lambda self, *a: None)
    app.quiet_var.set(True)
    app.quiet_start_var.set("0:30"); app.quiet_end_var.set("6")
    app.save_quiet()
    s = app.settings
    assert (s.quiet_enabled, s.quiet_start, s.quiet_end) == (True, "00:30", "06:00")
    assert app.quiet_start_var.get() == "00:30" and app.quiet_end_var.get() == "06:00"
    app.quiet_start_var.set("25:99"); app.quiet_end_var.set("abc")
    app.save_quiet()
    assert (s.quiet_start, s.quiet_end) == ("00:30", "06:00"), "ore invalide: revine la ultima valoare bună"
    assert app.quiet_start_var.get() == "00:30"


def test_quiet_badge_visible_only_inside_the_window(app, monkeypatch):
    import time as time_mod
    s = app.settings
    s.quiet_enabled, s.quiet_start, s.quiet_end = True, "00:00", "06:00"
    monkeypatch.setattr(time_mod, "time", lambda: NIGHT_3AM)
    app._update_quiet_badge()
    assert "pauză până la 06:00" in str(app.quiet_badge.cget("text"))
    monkeypatch.setattr(time_mod, "time", lambda: T0)
    app._update_quiet_badge()
    assert str(app.quiet_badge.cget("text")) == ""


def test_equal_start_and_end_has_no_effect_and_warns(app, monkeypatch):
    monkeypatch.setattr(Settings, "save", lambda self, *a: None)
    app.quiet_var.set(True); app.quiet_start_var.set("10:00"); app.quiet_end_var.set("10:00")
    app.save_quiet()
    assert not app.quiet_hours().active and "nu are efect" in log(app)


def test_values_typed_but_not_committed_are_saved_on_close(app, monkeypatch, tmp_path):
    """Regresie: o valoare tastată fără Enter / fără a ieși din câmp se pierdea la închidere."""
    target = tmp_path / "settings.json"
    monkeypatch.setattr(Settings, "save", lambda self, *a: ORIGINAL_SETTINGS_SAVE(self, target))
    monkeypatch.setattr(app, "_await_shutdown", lambda deadline: None)      # nu distrugem fereastra în test
    pl, tv_tab = tab(app, "PlaylistTab"), tab(app, "TvTunTab")
    pl._spin_vars["monitor_interval_min"].set("45")                         # tastat, necomis
    pl.timeout_var.set("90")
    tv_tab.interval_var.set("120")
    app.quiet_var.set(True); app.quiet_start_var.set("23:00"); app.quiet_end_var.set("7")

    app.close()
    saved = json.loads(target.read_text(encoding="utf-8"))
    assert saved["monitor_interval_min"] == 45 and saved["refresh_timeout_s"] == 90.0
    assert saved["tvtun_interval_min"] == 120
    assert (saved["quiet_enabled"], saved["quiet_start"], saved["quiet_end"]) == (True, "23:00", "07:00")


def test_scheduled_scan_waits_while_a_manual_scan_is_running(app, tv):
    """Un singur tab odată, chiar dacă o scanare programată e datorată în timpul uneia manuale."""
    tv_tab, clock, fake, check = tv
    app.settings.tvtun_monitor_enabled = True
    manual = add_entry(tv_tab, "https://tvtun.com/canal/?url=manual")
    due = add_entry(tv_tab, "https://tvtun.com/canal/?url=programat")
    due.next_check = _iso(T0 - 5)
    manual.next_check = _iso(T0 + 3600)
    tv_tab.driver.scan_now([manual.key])
    step(app, tv_tab, pumps=4)
    assert [c["url"] for c in fake.calls] == [manual.url], "programata așteaptă: un singur tab"
    fake.finish(**LIVE_OK)                                     # manuala s-a terminat
    step(app, tv_tab, clock, 5, pumps=3)
    assert due.url in [c["url"] for c in fake.calls], "abia acum pornește cea programată"
