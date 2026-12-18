"""Test de fum al interfeței: aplicația reală sub Xvfb, cu engine-ul Chrome înlocuit."""

import os
import shutil
import tkinter as tk
from concurrent.futures import Future
from pathlib import Path

import pytest

pytest.importorskip("tkinter")
if not os.environ.get("DISPLAY"):
    pytest.skip("necesită un display (rulează cu xvfb-run)", allow_module_level=True)

from tvtester import config
from tvtester.catalog.entries import EPG_MANUAL, EPG_NONE, ST_OK
from tvtester.models import Channel, Event, Kind
from tvtester.recheck import CheckResult

REAL_EPG = Path("/mnt/user-data/uploads/romania1.xml")
SYNTH = """<tv><channel id="Digi 24.ro"><display-name>Digi 24</display-name></channel>
<channel id="Kanal D.ro"><display-name>Kanal D</display-name></channel>
<programme start="20200101000000 +0000" stop="20991231235959 +0000" channel="Digi 24.ro"><title>Mereu</title></programme></tv>"""


@pytest.fixture
def app(monkeypatch, tmp_path):
    # date izolate, fără Chrome și fără rețea
    monkeypatch.setattr(config, "APP_HOME", tmp_path)
    from tvtester import browser as browser_mod
    from tvtester.ui import app as app_mod
    from tvtester.catalog.store import Catalog, StreamStore
    from tvtester.catalog.epg import EpgGuide
    from tvtester.settings import Settings

    monkeypatch.setattr(browser_mod.BrowserEngine, "start", lambda self, url=None: None)
    monkeypatch.setattr(browser_mod.BrowserEngine, "stop", lambda self: None)
    monkeypatch.setattr(browser_mod.BrowserEngine, "is_alive", lambda self: False)

    epg_file = tmp_path / "epg.xml"
    if REAL_EPG.exists():
        shutil.copy(REAL_EPG, epg_file)
    else:
        epg_file.write_text(SYNTH, encoding="utf-8")

    def fake_refresh(url, path, max_age, force, events):
        events.put(Event(Kind.EPG_LOADED, "test", EpgGuide.from_file(epg_file)))

    monkeypatch.setattr(app_mod, "start_epg_refresh", fake_refresh)
    monkeypatch.setattr(app_mod, "Catalog", lambda: Catalog(tmp_path / "c.json"))
    monkeypatch.setattr(app_mod, "StreamStore", lambda: StreamStore(tmp_path / "s.json"))
    from tvtester.catalog.tvtun_store import TvTunStore
    monkeypatch.setattr(app_mod, "TvTunStore", lambda: TvTunStore(tmp_path / "tvtun.json"))
    monkeypatch.setattr(app_mod.Settings, "load", classmethod(lambda cls, *a: Settings()))
    monkeypatch.setattr(Settings, "save", lambda self, *a: None)

    from tvtester.ui.theme import create_root
    root = create_root("tokyo-night-dark")
    instance = app_mod.App(root)
    instance._pump()
    yield instance
    instance._closing = True
    root.destroy()


def _pump(self):
    for _ in range(5):
        self.root.update()
        self._drain_once()


def _drain_once(self):
    import queue
    try:
        while True:
            self._handle_event(self.events.get_nowait())
    except queue.Empty:
        pass


@pytest.fixture(autouse=True)
def _helpers(monkeypatch):
    from tvtester.ui.app import App
    monkeypatch.setattr(App, "_pump", _pump, raising=False)
    monkeypatch.setattr(App, "_drain_once", _drain_once, raising=False)


def tab(app, name):
    return next(t for t in app.tabs if type(t).__name__ == name)


def test_startup_builds_all_tabs_and_loads_epg(app):
    assert [t.title for t in app.tabs] == ["Tester Embed", "TvTun", "Playlist"]
    assert app.guide is not None and len(app.guide) >= 2
    assert len(app.catalog.entries) >= 90
    playlist = tab(app, "PlaylistTab")
    assert len(playlist.tree.get_children()) == len(app.catalog.entries)
    assert "EPG:" in playlist.epg_info_var.get() and "neîncărcat" not in playlist.epg_info_var.get()


def test_buttons_follow_browser_state(app):
    assert all(b.instate(["disabled"]) for b in app._action_buttons)
    app._handle_event(Event(Kind.READY))
    assert all(not b.instate(["disabled"]) for b in app._action_buttons)
    app._handle_event(Event(Kind.STOPPED))
    assert all(b.instate(["disabled"]) for b in app._action_buttons)
    assert not tab(app, "EmbedTab").restart_button.instate(["disabled"])


def test_scrape_matches_catalog_and_adds_new(app):
    embed = tab(app, "EmbedTab")
    before = len(app.catalog.entries)
    raw = [
        Channel(name="HB0", url="https://canale-tv.net/channel/hb.html", referer="https://canale-tv.net/"),
        Channel(name="Digi 24", url="https://canale-tv.net/channel/digi-nou.html", referer="https://canale-tv.net/"),
        Channel(name="CANAL COMPLET NOU", url="https://canale-tv.net/channel/nou.html", referer="https://canale-tv.net/"),
    ]
    app._handle_event(Event(Kind.CHANNELS, data=raw))
    assert len(embed.channels) == 3
    assert len(app.catalog.entries) == before + 1          # doar cel necunoscut se adaugă
    new = app.catalog.find("https://canale-tv.net/channel/nou.html")
    assert new.label == "CANAL COMPLET NOU" and new.embed_url.endswith("nou.html")
    hbo = next(c for c in embed.channels if c.name == "HB0")
    assert hbo.tvg_id == "HBO.ro" or hbo.tvg_id.startswith("HBO")
    assert app.catalog.path.exists()                       # salvat pe disc
    assert len(tab(app, "PlaylistTab").tree.get_children()) == before + 1  # lista Playlist se vede nouă după refresh


def test_embed_stream_event_updates_catalog_only_for_embed_activity(app):
    embed = tab(app, "EmbedTab")
    entry = next(e for e in app.catalog.entries if e.embed_url)
    fut = Future(); fut.set_result(None)
    app.browser.open_channel = lambda url: fut
    embed.open_channel(embed._channel_from_entry(entry))
    # trafic de la TvTun NU trebuie atribuit canalului deschis (bug-ul din varianta veche)
    app._handle_event(Event(Kind.STREAM, "u", data={"url": "http://tvtun/x.m3u8", "referer": "r", "activity": "tvtun"}))
    assert app.streams.url_for(entry.key) != "http://tvtun/x.m3u8"
    app._handle_event(Event(Kind.STREAM, "u", data={"url": "http://cdn/new.m3u8", "referer": "https://canale-tv.net/", "activity": "embed"}))
    assert app.streams.url_for(entry.key) == "http://cdn/new.m3u8"
    assert app.streams.get(entry.key).status == "unknown"


def test_playlist_ops_move_toggle_group_modes(app, monkeypatch):
    pl = tab(app, "PlaylistTab")
    keys = [e.key for e in app.catalog.entries]
    pl.tree.selection_set(keys[1])
    pl.move(-1)
    assert [e.key for e in app.catalog.entries][:2] == [keys[1], keys[0]]
    pl.tree.selection_set(keys[1]); pl.move(-1)            # deja primul: nu se întâmplă nimic
    assert app.catalog.entries[0].key == keys[1]

    pl.tree.selection_set(keys[2]); pl.toggle_enabled()
    assert app.catalog.get(keys[2]).enabled is False
    pl.toggle_enabled()
    assert app.catalog.get(keys[2]).enabled is True

    pl.tree.selection_set(keys[3]); pl._set_mode(EPG_NONE)
    assert app.catalog.get(keys[3]).epg_mode == EPG_NONE and app.catalog.get(keys[3]).tvg_id == ""

    from tvtester.ui.tabs import playlist as pl_mod
    monkeypatch.setattr(pl_mod.simpledialog, "askstring", lambda *a, **k: "Grup Nou")
    pl.tree.selection_set(keys[4], keys[5]); pl.edit_group()
    assert app.catalog.get(keys[4]).group == app.catalog.get(keys[5]).group == "Grup Nou"

    pl.view_var.set("Fără EPG"); pl.refresh_tree()
    shown = pl.tree.get_children()
    assert keys[3] in shown and all(not app.catalog.get(k).effective_tvg_id() for k in shown)
    monkeypatch.setattr(pl_mod.messagebox, "showinfo", lambda *a, **k: None)
    pl.move(1)                                             # refuzat cât timp filtrul e activ
    pl.view_var.set("Toate"); pl.refresh_tree()


def test_epg_picker_manual_choice(app, monkeypatch):
    from tvtester.ui import epg_picker
    pl = tab(app, "PlaylistTab")
    entry = next(e for e in app.catalog.entries if e.label == "KANAL D2")
    pl.tree.selection_set(entry.key)

    def fake_show(self):
        self.query_var.set("kanal d")
        self.root_update = self.win.update()
        assert self._shown, "căutarea trebuie să dea sugestii"
        self.listbox.selection_clear(0, tk.END); self.listbox.selection_set(0)
        self._show_preview()
        self._choose()
        return self.result

    monkeypatch.setattr(epg_picker.EpgPicker, "show", fake_show)
    pl.edit_epg()
    assert entry.epg_mode == EPG_MANUAL and entry.tvg_id and app.guide.has(entry.tvg_id)


def test_auto_match_leaves_manual_and_none_alone(app):
    pl = tab(app, "PlaylistTab")
    e_manual = app.catalog.entries[0]
    app.catalog.set_epg(e_manual.key, "ID-Ales-De-Mine.ro", EPG_MANUAL)
    e_auto = app.catalog.entries[1]
    e_auto.tvg_id = "ceva-invalid"; e_auto.label = "Digi 24"; e_auto.tvg_name = "Digi 24"; e_auto.source_label = "Digi 24"
    pl.auto_match_all()
    assert e_manual.tvg_id == "ID-Ales-De-Mine.ro"
    assert e_auto.tvg_id == "Digi 24.ro"


def test_recheck_events_update_rows_and_status(app):
    pl = tab(app, "PlaylistTab")
    entry = next(e for e in app.catalog.entries if app.streams.get(e.key))
    app._handle_event(Event(Kind.RECHECK_PROGRESS, data=(entry.key, CheckResult(ST_OK, "ok", 5), 1, 1)))
    assert app.streams.get(entry.key).status == ST_OK
    assert pl.tree.set(entry.key, "stream") == "✓ OK"
    assert "st_ok" in pl.tree.item(entry.key, "tags")
    app._handle_event(Event(Kind.RECHECK_DONE, data={"total": 1, "done": 1, "counts": {ST_OK: 1}, "cancelled": False}))
    assert pl.check_button.cget("text") == "Verifică streamurile"


def test_export_flow_writes_valid_playlist(app, monkeypatch, tmp_path):
    pl = tab(app, "PlaylistTab")
    from tvtester.ui.tabs import playlist as pl_mod
    out = tmp_path / "out.m3u"
    monkeypatch.setattr(pl_mod.filedialog, "asksaveasfilename", lambda **k: str(out))
    pl.export_playlist()
    text = out.read_text(encoding="utf-8")
    assert text.startswith("#EXTM3U url-tvg=")
    assert text.count("#EXTINF") >= 50 and "group-title=" in text
    pl.groups_var.set(False); pl.export_playlist()
    assert "group-title=" not in out.read_text(encoding="utf-8")
    assert app.settings.last_dir == str(tmp_path)


# ---------- reîmprospătare cu Chrome: taburi paralele ----------

class FakeCapture:
    """Înlocuiește browser.capture_stream: futures pe care testul le termină manual."""

    def __init__(self):
        self.futures: dict[str, Future] = {}

    def __call__(self, url, timeout):
        future = Future()
        self.futures[url] = future
        return future

    def finish(self, url, found=True, reason="nimic"):
        key = url.rsplit("/", 1)[-1]
        self.futures[url].set_result(
            {"url": f"http://cdn/{key}/new.m3u8", "referer": "https://canale-tv.net/", "reason": ""}
            if found else {"url": "", "referer": "", "reason": reason}
        )


def _wait(app, condition, seconds=10.0):
    import time
    end = time.time() + seconds
    while time.time() < end:
        app._pump()
        if condition():
            return True
        time.sleep(0.03)
    return False


@pytest.fixture
def refresh_env(app, monkeypatch):
    from tvtester.ui.tabs import playlist as pl_mod
    pl = tab(app, "PlaylistTab")
    app.browser_state = "ready"
    dead = [e for e in app.catalog.entries if e.embed_url and app.streams.get(e.key)][:5]
    for e in dead:
        app.streams.apply_check(e.key, "dead", "test")
    for e in app.catalog.entries:
        if e not in dead:
            e.enabled = False
    fake = FakeCapture()
    app.browser.capture_stream = fake
    monkeypatch.setattr(pl_mod.messagebox, "askyesno", lambda *a, **k: True)
    monkeypatch.setattr(pl_mod, "check_stream", lambda u, r, t: CheckResult(ST_OK, "fake", 1))
    monkeypatch.setattr(pl_mod, "MANUAL_STAGGER_S", (0.0, 0.0))   # pauza anti-bot e testată separat
    return pl, dead, fake


def test_refresh_never_exceeds_parallel_limit_and_completes(app, refresh_env):
    pl, dead, fake = refresh_env
    pl.parallel_var.set("2")
    pl._save_refresh_options()
    pl.toggle_refresh()
    assert _wait(app, lambda: len(fake.futures) == 2)
    assert len(pl._refresh.inflight) == 2                      # exact 2 taburi, nu 5

    urls = [e.embed_url for e in dead]
    max_open = 2
    for url in urls:
        assert _wait(app, lambda: url in fake.futures), "următorul canal trebuie pornit când se eliberează un slot"
        max_open = max(max_open, len(pl._refresh.inflight))
        fake.finish(url)
        assert _wait(app, lambda: pl._refresh is None or url not in pl._refresh.inflight), "slotul trebuie eliberat"
    assert _wait(app, lambda: pl._refresh is None)
    assert max_open <= 2
    assert all(app.streams.get(e.key).url.endswith("/new.m3u8") for e in dead)
    assert _wait(app, lambda: all(app.streams.get(e.key).status == ST_OK for e in dead))  # recheck automat
    assert pl.refresh_button.cget("text") == "Reîmprospătează cu Chrome"


def test_refresh_parallel_can_be_changed_while_running(app, refresh_env):
    pl, dead, fake = refresh_env
    pl.parallel_var.set("1"); pl._save_refresh_options()
    pl.toggle_refresh()
    assert _wait(app, lambda: len(fake.futures) == 1)
    pl.parallel_var.set("3"); pl._save_refresh_options()       # utilizatorul mărește la mijloc
    assert _wait(app, lambda: len(fake.futures) == 3), "noua valoare se aplică imediat"
    pl.toggle_refresh()                                        # oprire
    assert pl._refresh is None


def test_refresh_stop_cancels_open_tabs(app, refresh_env):
    pl, dead, fake = refresh_env
    pl.parallel_var.set("3"); pl._save_refresh_options()
    pl.toggle_refresh()
    assert _wait(app, lambda: len(fake.futures) == 3)
    pl.toggle_refresh()
    assert all(f.cancelled() for f in fake.futures.values()), "oprirea anulează capturile => tab-urile se închid"
    assert pl._refresh is None and pl.refresh_button.cget("text") == "Reîmprospătează cu Chrome"
    assert len(fake.futures) == 3                              # nu mai pornește altele


def test_refresh_failed_capture_is_logged_and_run_continues(app, refresh_env):
    pl, dead, fake = refresh_env
    pl.parallel_var.set("1"); pl._save_refresh_options()
    pl.toggle_refresh()
    first = dead[0].embed_url
    assert _wait(app, lambda: first in fake.futures)
    fake.finish(first, found=False, reason="nu a apărut niciun manifest")
    assert _wait(app, lambda: dead[1].embed_url in fake.futures)           # trece la următorul
    log = app.log.text.get("1.0", tk.END)
    assert "nu a apărut niciun manifest" in log
    assert app.streams.get(dead[0].key).status == "dead"                    # neatins
    pl.toggle_refresh()


def test_refresh_stops_cleanly_if_chrome_is_not_running(app, refresh_env):
    from tvtester.models import BrowserNotRunning
    pl, dead, fake = refresh_env

    def boom(url, timeout):
        raise BrowserNotRunning("Browserul nu este pornit.")

    app.browser.capture_stream = boom
    pl.toggle_refresh()
    assert _wait(app, lambda: pl._refresh is None)
    assert "Chrome nu rulează" in app.log.text.get("1.0", tk.END)


def test_refresh_options_are_validated_clamped_and_saved(app):
    from tvtester.settings import REFRESH_PARALLEL_MAX
    pl = tab(app, "PlaylistTab")
    pl.parallel_var.set("3"); pl.timeout_var.set("60"); pl._save_refresh_options()
    assert (app.settings.refresh_parallel, app.settings.refresh_timeout_s) == (3, 60.0)
    pl.parallel_var.set("abc"); pl._save_refresh_options()
    assert pl.parallel_var.get() == "3"                        # text invalid: revine la valoarea bună
    pl.parallel_var.set("99"); pl.timeout_var.set("2"); pl._save_refresh_options()
    assert app.settings.refresh_parallel == REFRESH_PARALLEL_MAX and app.settings.refresh_timeout_s == 15.0
    pl.parallel_var.set("0"); pl._save_refresh_options()
    assert app.settings.refresh_parallel == 1


# ---------- temă ----------

def test_theme_switch_recolors_everything(app):
    from tvtester.ui import theme
    if not theme.HAVE_TTKBOOTSTRAP:
        pytest.skip("ttkbootstrap nu este instalat")
    themes = theme.available_themes()
    assert len(themes) >= 2
    pl, embed = tab(app, "PlaylistTab"), tab(app, "EmbedTab")
    before_bg = embed.channel_list.cget("background")
    before_bad = pl.tree.tag_configure("st_bad", "foreground")

    light = next(t for t in themes if t.endswith("light") or t in ("flatly", "cosmo", "litera"))
    app.switch_theme(light)
    app._pump()
    assert embed.channel_list.cget("background") != before_bg           # Listbox clasic recolorat
    assert pl.tree.tag_configure("st_bad", "foreground") != before_bad  # culorile rândurilor din noua paletă
    assert app.settings.theme == light
    assert not app.palette.is_dark

    app.switch_theme(themes[0])                                          # și înapoi, fără excepții
    app._pump()
    assert app.palette.is_dark
    assert app.switch_theme("tema-inexistenta") is None                  # nume necunoscut: ignorat


def test_chrome_badge_reflects_state(app):
    app._handle_event(Event(Kind.READY))
    assert "pornit" in str(app.chrome_badge.cget("text"))
    app._handle_event(Event(Kind.STOPPED))
    assert "oprit" in str(app.chrome_badge.cget("text"))


def test_details_card_shows_selected_channel(app):
    embed = tab(app, "EmbedTab")
    embed.channel_list.selection_set(3)
    embed._on_channel_selected()
    text = embed.details.get("1.0", tk.END)
    assert embed.visible[3].name in text or "HBO" in text
    assert "STREAM" in text.upper()


def test_app_runs_without_ttkbootstrap(monkeypatch, tmp_path):
    """Fără ttkbootstrap aplicația trebuie să pornească cu aspect standard (nicio excepție)."""
    from tvtester.ui import theme
    monkeypatch.setattr(theme, "HAVE_TTKBOOTSTRAP", False)
    assert theme.bs("success") == {}
    assert theme.available_themes() == []
    pal = theme.current_palette()
    assert pal.ok and pal.bg
    root = theme.create_root("orice")
    assert type(root).__name__ == "Tk"
    root.destroy()


def test_refresh_selected_only_refreshes_chosen_channels(app, refresh_env):
    pl, dead, fake = refresh_env
    chosen = [dead[1], dead[3]]
    pl.tree.selection_set([e.key for e in chosen])
    pl.refresh_selected()                                      # 2 canale: fără întrebare
    assert pl._refresh is not None and pl._refresh.queue + list(pl._refresh.inflight) != []
    assert _wait(app, lambda: len(fake.futures) == 2)
    assert set(fake.futures) == {e.embed_url for e in chosen}  # nimic în plus
    pl.toggle_refresh()                                        # oprire
    assert pl._refresh is None


def test_refresh_selected_includes_working_channels_and_ignores_empty_selection(app, refresh_env):
    pl, dead, fake = refresh_env
    pl.tree.selection_set([])
    pl.refresh_selected()
    assert pl._refresh is None and not fake.futures
    working = next(e for e in app.catalog.entries if e not in dead and e.embed_url)
    app.streams.apply_check(working.key, ST_OK, "test")
    pl.tree.selection_set([working.key])
    pl.refresh_selected()
    assert _wait(app, lambda: working.embed_url in fake.futures)
    pl.refresh_selected()                                      # a doua apăsare cât rulează: nu dublează
    assert len(fake.futures) == 1
    pl.toggle_refresh()


def test_refresh_all_button_still_uses_dead_channels_only(app, refresh_env):
    pl, dead, fake = refresh_env
    pl.tree.selection_set([dead[0].key])                       # selecția nu influențează butonul
    pl.toggle_refresh()
    assert _wait(app, lambda: len(fake.futures) >= 1)
    assert len(pl._refresh.queue) + len(pl._refresh.inflight) + pl._refresh.done == len(dead)
    pl.toggle_refresh()


def test_epg_url_entry_saves_valid_and_rejects_invalid(app, monkeypatch):
    from tvtester.ui.tabs import playlist as pl_mod
    pl = tab(app, "PlaylistTab")
    downloads, errors = [], []
    monkeypatch.setattr(app, "refresh_epg", lambda force: downloads.append(force))
    monkeypatch.setattr(pl_mod.messagebox, "showerror", lambda *a, **k: errors.append(a))
    pl.epg_url_var.set(" https://example.org/guide.xml ")
    pl._save_epg_url()
    assert app.settings.epg_url == "https://example.org/guide.xml" and downloads == [True]
    pl._save_epg_url()                                         # neschimbat: nu descarcă din nou
    assert downloads == [True]
    pl.epg_url_var.set("nu-e-url")
    pl._save_epg_url()
    assert errors and app.settings.epg_url == "https://example.org/guide.xml"
    assert pl.epg_url_var.get() == "https://example.org/guide.xml"


def _guide(tmp_path, ids):
    from tvtester.catalog.epg import EpgGuide
    path = tmp_path / "g.xml"
    path.write_text("<tv>" + "".join(f'<channel id="{i}"><display-name>{i}</display-name></channel>'
                                      for i in ids) + "</tv>", encoding="utf-8")
    return EpgGuide.from_file(path)


def test_auto_match_renames_catalog_ids_like_the_guide(app, tmp_path):
    from tvtester.catalog.entries import EPG_MANUAL, EPG_NONE
    pl = tab(app, "PlaylistTab")
    first, second, third = app.catalog.entries[:3]
    first.tvg_id, first.epg_mode = "Antena 1.ro", EPG_MANUAL      # manual: tot se redenumește (același ID)
    second.tvg_id, second.epg_mode = " hbo 2.ro", "auto"
    third.tvg_id, third.epg_mode = "Antena 1.ro", EPG_NONE        # «fără EPG»: neatins
    app.guide = _guide(tmp_path, ["Antena1.ro", "HBO2.ro"])
    pl.auto_match_all()
    assert (first.tvg_id, second.tvg_id, third.tvg_id) == ("Antena1.ro", "HBO2.ro", "Antena 1.ro")
    assert first.epg_mode == EPG_MANUAL
    before = [e.tvg_id for e in app.catalog.entries]
    pl.auto_match_all()                                           # a doua rulare: nimic de schimbat
    assert [e.tvg_id for e in app.catalog.entries] == before


def test_auto_match_saves_renamed_and_name_matched_ids_together(app, tmp_path):
    pl = tab(app, "PlaylistTab")
    first, second = app.catalog.entries[:2]
    first.tvg_id, first.epg_mode = "Antena 1.ro", "auto"          # redenumit prin spații
    second.tvg_id, second.epg_mode = "", "auto"
    second.label = second.tvg_name = second.source_label = "Pro TV Plus"
    app.guide = _guide(tmp_path, ["Antena1.ro", "Pro TV Plus"])   # al doilea: potrivit prin nume
    saved = []
    app.save_catalog = lambda: saved.append(1)
    pl.auto_match_all()
    assert (first.tvg_id, second.tvg_id) == ("Antena1.ro", "Pro TV Plus")
    assert saved, "ambele schimbări trebuie salvate"


def test_ids_missing_from_guide_lose_their_spaces(app, tmp_path):
    pl = tab(app, "PlaylistTab")
    entry = app.catalog.entries[0]
    entry.tvg_id, entry.epg_mode = "CBS Reality.ro", "auto"
    entry.label = entry.tvg_name = entry.source_label = "zzz inexistent"
    app.guide = _guide(tmp_path, ["Antena1.ro"])
    pl.auto_match_all()
    assert entry.tvg_id == "CBSReality.ro"

