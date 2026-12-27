"""Tabul Embed: lista canalelor de pe canale-tv.net, deschidere în iframe, detectare stream."""

from __future__ import annotations

import tkinter as tk
from concurrent.futures import Future
from dataclasses import replace
from tkinter import messagebox

from ...catalog.entries import ST_OK, NEEDS_REFRESH, CatalogEntry
from ...catalog.store import make_key
from ...config import MAIN_URL, USE_EXTENSIONS
from ...engine.candidates import mask_url
from ...engine.media_probe import ProbeStatus
from ...engine.verification import VerifiedCandidate
from ...models import Channel, Event, Kind
from ...util import humanize_age, is_http_url, shorten
from ..theme import bs, style_listbox, style_text, ttk
from .base import BaseTab


class EmbedTab(BaseTab):
    title = "Tester Embed"

    def __init__(self, app) -> None:
        super().__init__(app)
        self.channels: list[Channel] = []
        self.visible: list[Channel] = []
        self.streams: list[dict[str, str]] = []
        self.active_channel: Channel | None = None
        # pagina embed -> (id-ul capturii, {url original: candidat verificat})
        self._verified: dict[str, tuple[int, dict[str, VerifiedCandidate]]] = {}
        self.restart_button: ttk.Button | None = None
        # pagina embed -> id-ul capturii care a salvat deja un stream verificat
        self._saved_capture: dict[str, int] = {}

    # --------------------------------------------------------
    # UI
    # --------------------------------------------------------

    def build(self, parent: ttk.Frame) -> None:
        # ---- bara de sus: pagina sursă ----
        top = ttk.Frame(parent, padding=(4, 8, 4, 10))
        top.pack(fill=tk.X)

        ttk.Label(top, text="Pagina:").pack(side=tk.LEFT)

        self.url_var = tk.StringVar(value=self.app.settings.main_url or MAIN_URL)
        url_entry = ttk.Entry(top, textvariable=self.url_var, width=55)
        url_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=8)
        url_entry.bind("<Return>", lambda _e: self.open_main())

        self.app.add_action(top, "Deschide pagina", self.open_main, style="secondary-outline")
        self.app.add_action(top, "Citește canalele", self.read_channels, style="primary")

        # ---- panou: stânga canale, dreapta butoane ----
        main = ttk.PanedWindow(parent, orient=tk.HORIZONTAL)
        main.pack(fill=tk.BOTH, expand=True)

        left = ttk.Frame(main, padding=(0, 0, 10, 0))
        main.add(left, weight=1)

        ttk.Label(left, text="Canale disponibile", style="Heading.TLabel").pack(
            anchor=tk.W, pady=(0, 6)
        )

        self.filter_var = tk.StringVar()
        self.filter_var.trace_add("write", lambda *_: self._apply_filter())
        ttk.Entry(left, textvariable=self.filter_var).pack(fill=tk.X, pady=(0, 5))

        list_frame = ttk.Frame(left)
        list_frame.pack(fill=tk.BOTH, expand=True)

        self.channel_list = tk.Listbox(list_frame, exportselection=False)
        style_listbox(self.channel_list, self.app.palette)
        self.channel_list.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        scrollbar = ttk.Scrollbar(list_frame, orient=tk.VERTICAL, command=self.channel_list.yview)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        self.channel_list.configure(yscrollcommand=scrollbar.set)

        self.channel_list.bind("<<ListboxSelect>>", self._on_channel_selected)
        self.channel_list.bind("<Double-Button-1>", lambda _e: self.open_selected())
        self.channel_list.bind("<Return>", lambda _e: self.open_selected())

        self.app.add_action(left, "Deschide canalul", self.open_selected, fill=True, pady=(10, 4),
                            style="primary")
        self.app.add_action(left, "Închide player", self.close_player, fill=True, pady=(0, 3),
                            style="secondary-outline")

        right = ttk.Frame(main, padding=(10, 0, 0, 0))
        main.add(right, weight=3)

        ttk.Label(
            right,
            text=(
                "1. Deschide pagina cu canale   2. Citește canalele   3. Alege canalul\n"
                "Streamul detectat se salvează automat în catalog (tabul «Playlist»)."
            ),
            justify=tk.LEFT,
            style="Muted.TLabel",
        ).pack(anchor=tk.W, pady=(2, 12))

        buttons = ttk.Frame(right)
        buttons.pack(fill=tk.X, pady=5)

        self.app.add_action(buttons, "Play", self.play, style="success")
        self.app.add_action(buttons, "Reîncarcă", self.reload, style="secondary-outline")
        self.app.add_action(buttons, "Verifică playerul", self.inspect, style="info-outline")
        self.app.add_action(buttons, "Copiază stream", self.copy_stream, style="secondary-outline")
        self.app.add_action(buttons, "Copiază VLC", self.copy_vlc, style="secondary-outline")

        if USE_EXTENSIONS:
            self.app.add_action(buttons, "Instalează AdBlock", self.open_adblock,
                                style="secondary-outline")

        self.restart_button = ttk.Button(
            buttons, text="Repornește Chrome", command=self.restart_browser, **bs("danger-outline")
        )
        self.restart_button.pack(side=tk.LEFT, padx=3)

        card = ttk.LabelFrame(right, text="  Canalul selectat  ", padding=12)
        card.pack(fill=tk.BOTH, expand=True, pady=(14, 0))
        self.details = tk.Text(card, height=10, wrap=tk.WORD, state=tk.DISABLED, cursor="arrow")
        style_text(self.details, self.app.palette)
        self.details.pack(fill=tk.BOTH, expand=True)
        self._style_details()

        self.channels = [self._channel_from_entry(e) for e in self.app.catalog.entries if e.embed_url]
        self._apply_filter()
        self._update_details()

    # --------------------------------------------------------
    # CARDUL CU DETALII
    # --------------------------------------------------------

    def _style_details(self) -> None:
        pal = self.app.palette
        self.details.tag_configure("title", font=("Segoe UI", 15, "bold"), spacing3=6)
        self.details.tag_configure("key", foreground=pal.muted, font=("Segoe UI", 9))
        self.details.tag_configure("val", font=("Segoe UI", 10), spacing3=4)
        self.details.tag_configure("ok", foreground=pal.ok, font=("Segoe UI", 10, "bold"))
        self.details.tag_configure("bad", foreground=pal.bad, font=("Segoe UI", 10, "bold"))
        self.details.tag_configure("warn", foreground=pal.warn, font=("Segoe UI", 10, "bold"))
        self.details.tag_configure("mono", font=("Consolas", 9), foreground=pal.link, spacing3=4)

    def _update_details(self) -> None:
        channel = self._selected_channel()
        entry = self.app.catalog.get(channel.key) if channel and channel.key else None

        rows: list[tuple[str, str, str]] = []  # (etichetă, valoare, stil valoare)
        title = "Selectează un canal din listă."

        if channel is not None:
            title = entry.display_name if entry else channel.name
            if entry is not None:
                epg = entry.effective_tvg_id() or "fără EPG"
                rows.append(("Grup / EPG", f"{entry.group or '—'}   ·   {epg} ({entry.epg_mode})", "val"))

                guide = self.app.guide
                if guide is not None and entry.effective_tvg_id():
                    current, upcoming = guide.now_next(entry.effective_tvg_id(), count=2)
                    if current is not None:
                        rows.append(("Acum rulează", f"{current.start.astimezone():%H:%M}  {current.title}", "val"))
                    if upcoming:
                        nxt = "   ›   ".join(f"{p.start.astimezone():%H:%M} {p.title}" for p in upcoming)
                        rows.append(("Urmează", nxt, "val"))

                record = self.app.streams.get(entry.key)
                if record is None:
                    rows.append(("Stream", "încă nedetectat (deschide canalul și apasă Play)", "warn"))
                else:
                    style = {"ok": "ok", "dead": "bad", "decoy": "bad"}.get(record.status, "warn")
                    label = {"ok": "✓ funcționează", "dead": "✗ mort", "decoy": "⚠ decoy",
                             "blocked": "⚠ blocat (403)", "error": "⚠ eroare rețea"}.get(
                        record.status, "○ neverificat")
                    when = f"  ·  verificat {humanize_age(record.last_check)}" if record.last_check else ""
                    detail = f"  ·  {record.detail}" if record.detail else ""
                    rows.append(("Stare stream", label + when + detail, style))
                    rows.append(("URL stream", shorten(record.url, 90), "mono"))

            rows.append(("Pagină embed", shorten(channel.url, 90), "mono"))

        self.details.configure(state=tk.NORMAL)
        self.details.delete("1.0", tk.END)
        self.details.insert(tk.END, title + "\n", "title")
        for label, value, style in rows:
            self.details.insert(tk.END, label.upper() + "\n", "key")
            self.details.insert(tk.END, value + "\n", style)
        self.details.configure(state=tk.DISABLED)

    def on_browser_state(self, state: str) -> None:
        if self.restart_button is not None:
            self.restart_button.state(["!disabled"] if state == "stopped" else ["disabled"])

    def on_theme_changed(self) -> None:
        style_listbox(self.channel_list, self.app.palette)
        style_text(self.details, self.app.palette)
        self._style_details()
        self._update_details()

    def on_epg_changed(self) -> None:
        self._update_details()

    def on_catalog_changed(self) -> None:
        # Păstrăm lista curentă (poate venită din citirea paginii) și doar îi reîmprospătăm etichetele.
        self.channels = [self._with_entry_data(c) for c in self.channels]
        self._apply_filter()
        self._update_details()

    def on_stream_changed(self, key: str) -> None:
        self.on_catalog_changed()

    # --------------------------------------------------------
    # CATALOG <-> LISTĂ
    # --------------------------------------------------------

    def _channel_from_entry(self, entry: CatalogEntry, url: str = "") -> Channel:
        record = self.app.streams.get(entry.key)
        return Channel(
            name=entry.source_label,
            url=url or entry.embed_url,
            tvg_id=entry.effective_tvg_id(),
            tvg_name=entry.tvg_name or entry.source_label,
            display_label=entry.label,
            referer=(record.referer if record and record.referer else entry.referer) or MAIN_URL,
            stream_url=record.url if record else "",
            key=entry.key,
        )

    def _with_entry_data(self, channel: Channel) -> Channel:
        entry = self.app.catalog.get(channel.key) if channel.key else None
        return self._channel_from_entry(entry, channel.url) if entry else channel

    def _populate_from_scrape(self, raw: list[Channel]) -> None:
        """Potrivește canalele citite de pe pagină cu catalogul; cele noi se adaugă."""
        catalog = self.app.catalog
        guide = self.app.guide
        known = learned = new = 0
        channels: list[Channel] = []

        for item in raw:
            # Întâi numele exact de pe site: site-ul își schimbă adresele embed.
            entry = next((e for e in catalog.entries if e.source_label == item.name), None)
            if entry is None:
                entry = catalog.find(item.url, item.name)

            if entry is None:
                tvg_id = guide.auto_match(item.name) if guide else ""
                entry = catalog.add(
                    CatalogEntry(
                        key=make_key(item.name),
                        source_label=item.name,
                        label=item.name,
                        tvg_name=item.name,
                        embed_url=item.url,
                        tvg_id=tvg_id,
                        referer=item.referer or MAIN_URL,
                    )
                )
                new += 1
                self.app.log_line(
                    Kind.INFO,
                    f"Canal nou în catalog: {item.name}"
                    + (f" (EPG: {tvg_id})" if tvg_id else " (fără EPG; alege-l în tabul Playlist)"),
                )
            elif entry.embed_url != item.url:
                if entry.embed_url:
                    self.app.log_line(
                        Kind.INFO,
                        f"Adresă embed actualizată: {item.name}: {entry.embed_url} -> {item.url}",
                    )
                entry.embed_url = item.url
                learned += 1
                known += 1
            else:
                known += 1

            channels.append(self._channel_from_entry(entry, item.url))

        if new or learned:
            self.app.save_catalog()
            self.app.notify_catalog_changed(source=self)  # tabul Playlist trebuie să vadă canalele noi

        self.channels = channels
        self._apply_filter()
        self.app.log_line(
            Kind.INFO,
            f"Au fost găsite {len(raw)} canale ({known} cunoscute, {new} noi, "
            f"{learned} cu pagină embed nouă sau actualizată).",
        )
        if not raw:
            self.app.log_line(Kind.WARNING, "Nu au fost găsite câmpuri embed.")

    # --------------------------------------------------------
    # EVENIMENTE
    # --------------------------------------------------------

    def handle_event(self, event: Event) -> bool:
        if event.kind == Kind.CHANNELS:
            self._populate_from_scrape(event.data or [])
            return True

        if event.kind == Kind.STREAM and isinstance(event.data, dict):
            # Doar traficul produs de un canal deschis aici (nu cel de la TvTun).
            if event.data.get("activity") == "embed":
                self._on_stream(event.data)
            return False  # rămâne și în log

        if event.kind == Kind.CANDIDATE_CAPTURE_STARTED and isinstance(event.data, dict):
            self._on_capture_started(event.data)
            return True

        if event.kind == Kind.CANDIDATE_RESULT and isinstance(event.data, dict):
            self._on_candidate_result(event.data)
            return True  # date pentru pașii următori, nu mesaj de log

        return False

    def _on_capture_started(self, data: dict) -> None:
        channel_url, capture_id = data["channel_url"], data["capture_id"]
        if capture_id > self._verified.get(channel_url, (0, {}))[0]:
            self._verified[channel_url] = (capture_id, {})

    def _on_candidate_result(self, data: dict) -> None:
        channel_url, capture_id = data["channel_url"], data["capture_id"]
        current_id, results = self._verified.get(channel_url, (0, {}))
        if capture_id != current_id:
            return  # altă captură decât cea curentă
        verified: VerifiedCandidate = data["verified"]
        results[verified.candidate.url] = verified
        if data.get("embed"):
            self._log_verification(verified)
            self._save_verified(channel_url, capture_id, verified)

    def _log_verification(self, verified: VerifiedCandidate) -> None:
        result = verified.result
        info = ", ".join(result.video_codecs + result.audio_codecs) or result.reason
        kind = Kind.INFO if result.status is ProbeStatus.VALID else Kind.WARNING
        self.app.log_line(
            kind,
            f"VERIFICARE {result.status.value} ({info or '-'}): "
            f"{shorten(mask_url(verified.candidate.url), 100)}",
        )

    def _save_verified(self, channel_url: str, capture_id: int,
                       verified: VerifiedCandidate) -> None:
        """Salvează în catalog primul playlist VALID al capturii."""
        result = verified.result
        # Un segment izolat poate fi și el VALID: se salvează doar playlisturi HLS/DASH.
        is_playlist = any(name in result.format_name for name in ("hls", "dash"))
        if (result.status is not ProbeStatus.VALID or not is_playlist
                or self._saved_capture.get(channel_url) == capture_id):
            return

        channel = self.active_channel
        is_active = channel is not None and channel.url == channel_url
        if not is_active:  # s-a trecut între timp la alt canal
            channel = next((c for c in self.channels if c.url == channel_url), None)
        if channel is None or not channel.key:
            return

        url = verified.candidate.url
        referer = verified.candidate.referer or channel.referer or MAIN_URL
        self._saved_capture[channel_url] = capture_id
        if is_active:
            self.streams.append({"url": url, "referer": referer, "activity": "embed"})
            self.active_channel = replace(channel, referer=referer, stream_url=url)
        self.app.streams.set_found(channel.key, url, referer)
        self.app.streams.apply_check(channel.key, ST_OK, "decodat cu FFmpeg")
        self.app.save_streams()
        self.app.notify_stream_changed(channel.key)
        if hasattr(self.app, "central_sync"):
            self.app.central_sync.sync_source("canale_tv_net")
        self.app.log_line(Kind.INFO, f"Stream verificat salvat în catalog: {channel.name}")

    def verified_candidates(self, channel_url: str) -> list[VerifiedCandidate]:
        """Rezultatele ultimei capturi verificate pentru pagina embed (în ordinea sosirii)."""
        return list(self._verified.get(channel_url, (0, {}))[1].values())

    def _on_stream(self, data: dict[str, str]) -> None:
        self.streams.append(data)
        url = data.get("url", "")
        channel = self.active_channel
        if channel is not None and url:
            referer = data.get("referer") or channel.referer or MAIN_URL
            self.active_channel = Channel(
                name=channel.name,
                url=channel.url,
                tvg_id=channel.tvg_id,
                tvg_name=channel.tvg_name,
                display_label=channel.display_label,
                referer=referer,
                stream_url=url,
                key=channel.key,
            )
            if channel.key and is_http_url(url):
                self.app.streams.set_found(channel.key, url, referer)
                self.app.save_streams()
                self.app.notify_stream_changed(channel.key)
                # Declanșează sincronizarea centrală doar pentru Canale-TV.net
                # (doar dacă este configurată și activă, folosind coalescing)
                if hasattr(self.app, "central_sync"):
                    self.app.central_sync.sync_source("canale_tv_net")

        self.app.set_status("Stream găsit: " + shorten(url, 80))

    # --------------------------------------------------------
    # ACȚIUNI
    # --------------------------------------------------------

    def open_main(self) -> None:
        url = self.url_var.get().strip()

        if not is_http_url(url):
            messagebox.showerror("URL", "Introdu o adresă HTTP sau HTTPS validă.")
            return

        if url != self.app.settings.main_url:
            self.app.settings.main_url = url
            self.app.save_settings()

        self.app.safe(self.app.browser.open_page, url)

    def read_channels(self) -> None:
        self.app.log_line(Kind.INFO, "Citesc canalele din pagina curentă...")
        self.app.safe(self.app.browser.read_channels)

    def open_channel(self, channel: Channel) -> "Future | None":
        """Deschide un canal în Chrome; întoarce Future-ul operației (None dacă Chrome nu rulează)."""
        self.active_channel = channel
        self.streams.clear()
        self.app.log_line(Kind.INFO, "=" * 60)
        self.app.log_line(
            Kind.INFO,
            f"CANAL: {channel.name}" + (f" | tvg-id: {channel.tvg_id}" if channel.tvg_id else ""),
        )
        self.app.log_line(Kind.INFO, f"URL: {channel.url}")
        return self.app.safe(self.app.browser.open_channel, channel.url)

    def open_entry(self, entry: CatalogEntry) -> "Future | None":
        """Folosit de «Reîmprospătează cu Chrome» din tabul Playlist."""
        if not entry.embed_url:
            return None
        return self.open_channel(self._channel_from_entry(entry))

    def open_selected(self) -> None:
        channel = self._selected_channel()

        if channel is None:
            messagebox.showinfo("Canal", "Selectează mai întâi un canal.")
            return

        self.open_channel(channel)

    def close_player(self) -> None:
        self.app.safe(self.app.browser.close_channel)

    def play(self) -> None:
        self.app.safe(self.app.browser.play)

    def reload(self) -> None:
        self.app.safe(self.app.browser.reload_channel)

    def inspect(self) -> None:
        self.app.safe(self.app.browser.inspect_player)

    def copy_stream(self) -> None:
        if not self.streams:
            self.app.log_line(Kind.WARNING, "Niciun stream detectat încă. Apasă Play pe canal.")
            return

        self.app.to_clipboard(self.streams[-1]["url"])
        self.app.log_line(Kind.INFO, "URL-ul streamului a fost copiat.")

    def copy_vlc(self) -> None:
        if not self.streams:
            self.app.log_line(Kind.WARNING, "Niciun stream detectat încă. Apasă Play pe canal.")
            return

        stream = self.streams[-1]
        command = f'vlc "{stream["url"]}"'

        if stream.get("referer"):
            command = f'vlc --http-referrer="{stream["referer"]}" "{stream["url"]}"'

        self.app.to_clipboard(command)
        self.app.log_line(Kind.INFO, f"Comandă copiată: {shorten(command, 120)}")

    def open_adblock(self) -> None:
        self.app.safe(self.app.browser.open_adblock_store)

    def restart_browser(self) -> None:
        url = self.url_var.get().strip()
        self.app.set_browser_state("starting")
        self.app.set_status("Repornesc Chrome...")
        self.app.browser.start(url if is_http_url(url) else MAIN_URL)

    # --------------------------------------------------------
    # LISTA DE CANALE
    # --------------------------------------------------------

    def _apply_filter(self) -> None:
        query = self.filter_var.get().strip().lower()

        selected = self._selected_channel()
        selected_url = selected.url if selected else ""
        scroll = self.channel_list.yview()[0]

        self.visible = [
            c for c in self.channels if query in c.name.lower() or query in c.tvg_id.lower()
        ]

        self.channel_list.delete(0, tk.END)
        for index, channel in enumerate(self.visible, start=1):
            epg_tag = f" [{channel.tvg_id}]" if channel.tvg_id else ""
            self.channel_list.insert(
                tk.END, f"{index:03d}  {channel.name}{epg_tag}{self._status_mark(channel)}"
            )
            if selected_url and channel.url == selected_url:
                self.channel_list.selection_set(index - 1)
                self.channel_list.activate(index - 1)

        self.channel_list.yview_moveto(scroll)

    def _status_mark(self, channel: Channel) -> str:
        record = self.app.streams.get(channel.key) if channel.key else None
        if record is None:
            return ""
        if record.status == ST_OK:
            return "  ✓"
        if record.status in NEEDS_REFRESH:
            return "  ✗"
        return ""

    def _selected_channel(self) -> Channel | None:
        selection = self.channel_list.curselection()
        return self.visible[selection[0]] if selection else None

    def _on_channel_selected(self, _event=None) -> None:
        channel = self._selected_channel()
        self._update_details()

        if channel:
            info = f"Selectat: {channel.name}"
            if channel.tvg_id:
                info += f" -> {channel.tvg_id}"
            self.app.set_status(info)
