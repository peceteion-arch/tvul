"""Pilotul monitorizării automate: leagă planificatorul (catalog/monitor.py) de interfață și Chrome.

La fiecare ~3 secunde (în thread-ul UI, prin `after`):
  1. strânge capturile terminate (URL nou -> salvare + verificare HTTP);
  2. pornește verificările HTTP datorate (în fundal, câteva zeci odată);
  3. pornește O singură captură cu Chrome, doar dacă planificatorul o permite
     (pauză aleatorie între capturi, plafon pe oră, disjunctor anti-bot).

Capturile automate sunt mereu seriale (un tab odată): ritmul lent e tocmai ce ține
protecția anti-bot a site-ului departe.
"""

from __future__ import annotations

import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING

from ..catalog.monitor import Monitor, format_wait, policy_from_settings, seconds_until
from ..models import Event, Kind
from ..recheck import CheckResult, check_stream

if TYPE_CHECKING:
    from .tabs.playlist import PlaylistTab

TICK_MS = 3000
SAVE_EVERY_S = 20.0
MAX_CHECKS_PER_TICK = 25


class CaptureSlot:
    """O captură în curs (un tab deschis în Chrome)."""

    def __init__(self, future, started: float) -> None:
        self.future = future
        self.started = started


class MonitorDriver:
    def __init__(self, tab: "PlaylistTab") -> None:
        self.tab = tab
        self.app = tab.app
        self.monitor = Monitor(lambda: policy_from_settings(self.app.settings), quiet_fn=self.app.quiet_hours)
        self.slots: dict[str, CaptureSlot] = {}   # capturi automate în curs
        self.checking: set[str] = set()           # verificări HTTP pornite de monitor, în curs
        self.dirty = False
        self._after_id = None
        self._last_save = time.monotonic()
        self._announced_pause = 0.0
        self._net_warned = False

    # --------------------------------------------------------
    # pornire / oprire
    # --------------------------------------------------------

    @property
    def enabled(self) -> bool:
        return bool(self.app.settings.monitor_enabled)

    @property
    def running(self) -> bool:
        return self._after_id is not None

    def set_enabled(self, on: bool) -> None:
        self.app.settings.monitor_enabled = on
        self.app.save_settings()
        if on:
            self.app.log_line(
                Kind.INFO,
                f"Monitorizare pornită: verific la {self.app.settings.monitor_interval_min} min "
                "(per canal se poate schimba cu «Interval…»).",
            )
            self.start()
        else:
            self.stop()
            self.app.log_line(Kind.INFO, "Monitorizare oprită.")
        self.tab.monitor_info_var.set(self.summary())
        self.tab.update_monitor_column()

    def start(self) -> None:
        if self._after_id is None and self.enabled:
            self._after_id = self.app.root.after(1500, self._tick)

    def stop(self) -> None:
        if self._after_id is not None:
            self.app.root.after_cancel(self._after_id)
            self._after_id = None
        self.cancel_captures()
        self.flush(force=True)

    def cancel_captures(self) -> None:
        """Oprește capturile automate în curs (tab-urile se închid) și le restituie încercarea."""
        for key, slot in list(self.slots.items()):
            slot.future.cancel()
            self.monitor.abort_capture(key, self.app.streams.get(key))
        if self.slots:
            self.dirty = True
        self.slots.clear()

    # --------------------------------------------------------
    # bucla
    # --------------------------------------------------------

    def _tick(self) -> None:
        self._after_id = None
        if not self.enabled:
            return
        try:
            self._harvest()
            self._schedule_checks()
            self._schedule_captures()
            self.flush()
            self.tab.update_monitor_column()
            self.tab.monitor_info_var.set(self.summary())
        except Exception as exc:  # noqa: BLE001 - o eroare într-un tick nu are voie să oprească monitorizarea
            self.app.log_line(Kind.ERROR, f"Monitorizare: {exc}")
        finally:
            if self.enabled and self._after_id is None:
                self._after_id = self.app.root.after(TICK_MS, self._tick)

    def flush(self, force: bool = False) -> None:
        if self.dirty and (force or time.monotonic() - self._last_save >= SAVE_EVERY_S):
            self.app.save_streams()
            self.dirty = False
            self._last_save = time.monotonic()

    # ---------- 1) capturi terminate ----------

    def _harvest(self) -> None:
        settings = self.app.settings
        for key, slot in list(self.slots.items()):
            overdue = time.monotonic() - slot.started > settings.refresh_timeout_s + 30
            if not (slot.future.done() or overdue):
                continue
            if not slot.future.done():
                slot.future.cancel()
            del self.slots[key]
            self._capture_finished(key, slot)

    def _capture_finished(self, key: str, slot: CaptureSlot) -> None:
        record = self.app.streams.get(key)
        entry = self.app.catalog.get(key)
        if record is None or entry is None:
            self.monitor.abort_capture(key)
            return

        name = entry.display_name
        limit = self.monitor.policy.max_attempts

        if slot.future.cancelled():
            self.monitor.abort_capture(key, record)
            return
        try:
            result = slot.future.result(timeout=0)
        except (Exception, asyncio.CancelledError) as exc:  # noqa: BLE001
            result = {"url": "", "referer": "", "reason": str(exc) or "eroare engine"}

        self.dirty = True
        url = result.get("url", "")

        if url:
            changed = self.app.streams.set_found(key, url, result.get("referer", ""))
            self.monitor.on_capture_result(key, record, entry, captured=True)
            self.app.notify_stream_changed(key, source=self.tab)
            self.app.log_line(
                Kind.INFO,
                f"{name}: " + ("stream nou prins; îl verific." if changed else "același stream; îl verific."),
            )
            self._spawn_checks([key])
            self._maybe_sync_central("canale_tv_net")
            return

        reason = result.get("reason") or "nimic prins"
        decision = self.monitor.on_capture_result(key, record, entry, captured=False, reason=reason)
        if decision == "retry":
            wait = self._seconds_until_refresh(record)
            self.app.log_line(
                Kind.WARNING,
                f"{name}: captura {record.attempts}/{limit} a eșuat ({reason}); reîncerc peste ~{format_wait(wait)}.",
            )
        else:
            self.app.log_line(
                Kind.WARNING,
                f"{name}: captura {limit}/{limit} a eșuat ({reason}). Renunț pentru moment; "
                f"reverific peste {format_wait(self._seconds_until_check(record))}.",
            )
        self._maybe_sync_central("canale_tv_net")
        self.tab.refresh_row(key)

    # ---------- 2) verificări HTTP ----------

    def _schedule_checks(self) -> None:
        if self.tab.recheck_running():
            return  # o verificare manuală completă rulează deja; nu o dublăm
        due = self.monitor.due_checks(
            self.app.catalog.entries, self.app.streams, exclude=self.checking, limit=MAX_CHECKS_PER_TICK
        )
        self._spawn_checks(due)

    def _spawn_checks(self, keys: list[str]) -> None:
        items: list[tuple[str, str, str]] = []
        for key in keys:
            record = self.app.streams.get(key)
            entry = self.app.catalog.get(key)
            if record is not None and entry is not None and key not in self.checking:
                items.append((key, record.url, record.referer or entry.referer))
        if not items:
            return

        self.checking.update(key for key, _url, _ref in items)
        timeout = self.app.settings.recheck_timeout_s
        workers = self.app.settings.recheck_workers
        events = self.app.events

        def one(item: tuple[str, str, str]) -> tuple[str, CheckResult]:
            key, url, referer = item
            return key, check_stream(url, referer, timeout)

        def run() -> None:
            total = len(items)
            with ThreadPoolExecutor(max_workers=workers) as pool:
                for index, (key, result) in enumerate(pool.map(one, items), start=1):
                    events.put(Event(Kind.RECHECK_PROGRESS, data=(key, result, index, total)))

        threading.Thread(target=run, name="monitor-check", daemon=True).start()

    def owns_check(self, key: str) -> bool:
        """True dacă verificarea a fost pornită de monitor (el își loghează singur tranzițiile)."""
        return key in self.checking

    def on_check_result(self, key: str, result: CheckResult) -> None:
        """Apelat din tabul Playlist pentru ORICE rezultat de verificare."""
        self.checking.discard(key)
        if not self.enabled:
            return
        record = self.app.streams.get(key)
        entry = self.app.catalog.get(key)
        if record is None or entry is None:
            return

        was_down = record.attempts > 0 or record.giveups > 0
        decision = self.monitor.on_check(record, entry, result.status)
        self.dirty = True
        name = entry.display_name
        limit = self.monitor.policy.max_attempts

        if decision == "outage":
            self.app.log_line(
                Kind.WARNING,
                f"{name}: nu mai e live ({result.detail or result.status}). "
                f"Încerc reîmprospătarea (max {limit}, la câte 1-2 min distanță).",
            )
        elif decision == "retry":
            self.app.log_line(
                Kind.WARNING,
                f"{name}: încă nefuncțional după captură; reîncerc peste "
                f"~{format_wait(self._seconds_until_refresh(record))} ({record.attempts}/{limit} încercate).",
            )
        elif decision == "giveup":
            self.app.log_line(
                Kind.WARNING,
                f"{name}: renunț pentru moment; reverific peste {format_wait(self._seconds_until_check(record))}.",
            )
        elif decision == "ok":
            self._net_warned = False
            if was_down:
                self.app.log_line(Kind.INFO, f"{name}: din nou funcțional.")
        elif decision == "network" and not self._net_warned:
            self._net_warned = True
            self.app.log_line(
                Kind.WARNING,
                f"Eroare de rețea la verificarea «{name}» (internetul tău?). Nu pornesc reîmprospătări "
                "pentru erori de rețea; reverific în 1-2 min.",
            )
        # Monitorul a schibat o stare relevantă a canalului (dead/ok/network/retry/giveup):
        # declanșează o sincronizare centrală (coalescing + rate-limiting în service).
        self._maybe_sync_central("canale_tv_net")
        self.tab.refresh_row(key)

    # ---------- 3) o captură, doar dacă e permis ----------

    def _maybe_sync_central(self, source_key: str) -> None:
        """Declanșează o sincronizare centrală neblocantă, doar dacă serviciul există și e activ."""
        central = getattr(self.app, "central_sync", None)
        if central is not None:
            central.sync_source(source_key)

    def _schedule_captures(self) -> None:
        if self.app.browser_state != "ready" or self.tab.manual_refresh_running():
            return

        remaining = self.monitor.pause_remaining()
        if remaining > 0:
            if self._announced_pause != self.monitor.paused_until:
                self._announced_pause = self.monitor.paused_until
                self.app.log_line(
                    Kind.WARNING,
                    f"Capturi suspendate {format_wait(remaining)}: {self.monitor.pause_reason}. "
                    "Verificările HTTP continuă.",
                )
            return

        key = self.monitor.pick_refresh(self.app.catalog.entries, self.app.streams, max_inflight=1)
        if key is None:
            return

        entry = self.app.catalog.get(key)
        record = self.app.streams.get(key)
        if entry is None or record is None:
            return

        future = self.app.safe(
            self.app.browser.capture_stream, entry.embed_url, self.app.settings.refresh_timeout_s
        )
        if future is None:
            return  # Chrome nu rulează; încercăm din nou la tick-ul următor

        self.monitor.mark_capture_started(key, record)
        self.slots[key] = CaptureSlot(future, time.monotonic())
        self.dirty = True
        self.app.log_line(
            Kind.INFO,
            f"{entry.display_name}: reîmprospătare {record.attempts}/{self.monitor.policy.max_attempts}...",
        )
        self.tab.refresh_row(key)

    # --------------------------------------------------------
    # text pentru interfață
    # --------------------------------------------------------

    def _seconds_until_refresh(self, record) -> float:
        return seconds_until(record.refresh_due, self.monitor.clock())

    def _seconds_until_check(self, record) -> float:
        return seconds_until(record.next_check, self.monitor.clock())

    def summary(self) -> str:
        if not self.enabled:
            return "Monitorizare oprită"
        parts = ["Monitorizare activă"]
        if self.checking:
            parts.append(f"{len(self.checking)} verificări în curs")
        if self.slots:
            parts.append(f"{len(self.slots)} tab deschis")
        quiet_left, quiet_end = self.monitor.quiet_info()
        if quiet_left > 0:
            parts.append(f"pauză orară până la {quiet_end}")
        pause = self.monitor.pause_remaining()
        if pause > 0:
            parts.append(f"capturi suspendate {format_wait(pause)} ({self.monitor.pause_reason})")
        return "  ·  ".join(parts)
