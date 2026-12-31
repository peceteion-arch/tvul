"""Planificatorul monitorizării automate: verificări periodice + reîmprospătare «politicoasă».

Logică pură (fără UI, fără Chrome, fără rețea): ceasul și generatorul aleator se injectează,
deci tot comportamentul se testează fără să aștepți minute reale.

Ciclul unui canal:

    OK ──(la fiecare `interval`, ±10%)──► verificare HTTP
      ▲                                        │ mort
      │ stream bun                             ▼
      └──────────── captură nouă ◄── încercarea 1 (imediat) ─► 2 (după 60-120 s) ─► 3 ─► CEDEZ
                                                                                         │
                          pauza până la reverificare crește: interval × 2, × 4, ... (max 6 h)

Măsuri împotriva protecției anti-bot a site-ului (ai observat că intrarea rapidă o declanșează):

* capturile pornesc la distanță ALEATORIE una de alta (implicit 20-60 s), niciodată în rafală;
* plafon de capturi pe oră;
* «disjunctor»: după câteva capturi eșuate la rând, toate capturile se opresc o vreme;
  la un semn clar de anti-bot (challenge, HTTP 403/429) pauza e mai lungă;
* primele verificări se împrăștie în timp (nu pornesc toate deodată), iar intervalele au jitter;
* o pană de internet (erori de rețea) NU declanșează capturi, doar reverificări rapide.
"""

from __future__ import annotations

import random
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Iterable, Protocol

from .quiet import QuietHours
from .entries import (RECHECK_DEFAULT, RECHECK_MAX_MIN, RECHECK_OFF, ST_ERROR, ST_OK,
                      CatalogEntry, StreamRecord)
from typing import Any

MIN_INTERVAL_S = 30.0
NETWORK_ERRORS_BEFORE_DEAD = 3


class _Streams(Protocol):
    def get(self, key: str) -> StreamRecord | None: ...


@dataclass(frozen=True)
class MonitorPolicy:
    interval_min: float = 15.0
    max_attempts: int = 3
    retry_min_s: float = 60.0
    retry_max_s: float = 120.0
    gap_min_s: float = 20.0          # pauza aleatorie între pornirile a două capturi
    gap_max_s: float = 60.0
    max_captures_per_hour: int = 30
    breaker_failures: int = 4        # capturi eșuate la rând până la pauză generală
    breaker_pause_min: float = 15.0
    antibot_pause_min: float = 30.0
    backoff_cap_h: float = 6.0
    jitter: float = 0.10             # ±10% pe intervalele regulate


def policy_from_settings(settings, interval_min: float | None = None) -> MonitorPolicy:
    """Politica din setări. `interval_min` suprascrie intervalul (TvTun are propriul implicit)."""
    return MonitorPolicy(
        interval_min=float(settings.monitor_interval_min if interval_min is None else interval_min),
        max_attempts=int(settings.monitor_max_attempts),
        retry_min_s=float(settings.monitor_retry_min_s),
        retry_max_s=float(settings.monitor_retry_max_s),
        gap_min_s=float(settings.monitor_gap_min_s),
        gap_max_s=float(settings.monitor_gap_max_s),
        max_captures_per_hour=int(settings.monitor_max_captures_per_hour),
    )


# ------------------------------------------------------------
# Timp
# ------------------------------------------------------------

def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).replace(microsecond=0).isoformat()


def _ts(value: str) -> float | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def seconds_until(value: str, now: float) -> float:
    """Secunde până la momentul ISO `value` (0 dacă a trecut sau lipsește)."""
    target = _ts(value)
    return 0.0 if target is None else max(0.0, target - now)


def format_wait(seconds: float) -> str:
    seconds = max(0, int(round(seconds)))
    if seconds < 90:
        return f"{seconds} s"
    minutes = round(seconds / 60)
    if minutes < 120:
        return f"{minutes} min"
    hours, rest = divmod(minutes, 60)
    return f"{hours} h {rest} min" if rest else f"{hours} h"


class Monitor:
    """Starea planificării. Modifică direct `StreamRecord`-urile (se salvează în streams.json)."""

    def __init__(
        self,
        policy_fn: Callable[[], MonitorPolicy],
        clock: Callable[[], float] = time.time,
        rng: random.Random | None = None,
        quiet_fn: Callable[[], QuietHours] | None = None,
    ) -> None:
        self._policy_fn = policy_fn
        self.clock = clock
        self.rng = rng or random.Random()
        self._quiet_fn = quiet_fn

        self.inflight: set[str] = set()   # canale cu captură în curs
        self.paused_until = 0.0
        self.pause_reason = ""
        self.consecutive_failures = 0
        self._starts: deque[float] = deque()
        self._last_start = float("-inf")
        self._gap = 0.0

    @property
    def policy(self) -> MonitorPolicy:
        return self._policy_fn()

    # ---------- pauza orară ----------

    def is_quiet(self) -> bool:
        """În pauza orară nu pornește nicio verificare și nicio captură AUTOMATĂ."""
        return self._quiet_fn is not None and self._quiet_fn().is_quiet(self.clock())

    def quiet_info(self) -> tuple[float, str]:
        """(secunde rămase din pauză, ora de sfârșit «HH:MM»); (0, "") dacă nu suntem în pauză."""
        if self._quiet_fn is None:
            return 0.0, ""
        quiet = self._quiet_fn()
        left = quiet.seconds_left(self.clock())
        return (left, quiet.end_label) if left > 0 else (0.0, "")

    # ---------- intervale ----------

    def interval_s(self, entry: CatalogEntry) -> float | None:
        """Intervalul canalului în secunde; None = monitorizare oprită pentru el."""
        if entry.recheck_min == RECHECK_OFF:
            return None
        minutes = entry.recheck_min if entry.recheck_min > 0 else self.policy.interval_min
        return max(MIN_INTERVAL_S, minutes * 60.0)

    def _jittered(self, seconds: float) -> float:
        spread = self.policy.jitter
        return seconds * self.rng.uniform(1 - spread, 1 + spread)

    def _set_next(self, record: StreamRecord, seconds: float) -> None:
        record.next_check = _iso(self.clock() + seconds)

    def schedule_regular(self, record: StreamRecord, entry: CatalogEntry) -> None:
        interval = self.interval_s(entry)
        if interval is None:
            record.next_check = ""
        else:
            self._set_next(record, self._jittered(interval))

    def reschedule(self, record: StreamRecord, entry: CatalogEntry) -> None:
        """După schimbarea intervalului unui canal: reprogramare de la zero."""
        record.attempts = record.giveups = record.errors = 0
        record.refresh_due = ""
        self.schedule_regular(record, entry)

    def due_vod_items(
        self,
        entries: Iterable[CatalogEntry],
        streams: _Streams,
        exclude: Iterable[str] = (),
        limit: int = 25,
    ) -> list[tuple[str, Any]]:
        """Returnează itemuri VOD datorate (entry_key, item). Exclude canale în `inflight`."""
        if self.is_quiet():
            return []
        now = self.clock()
        # `inflight` conține doar entry_key (pentru canale LIVE).
        # Pentru VOD, trebuie să evităm canalele LIVE în curs.
        skip = set(exclude) | self.inflight
        due: list[tuple[float, str, Any]] = []

        for entry in entries:
            if not entry.enabled or entry.key in skip:
                continue

            # entry.items conține TvTunItem-urile VOD.
            # Verificăm dacă e VOD și are iteme.
            # (Presupunem că entry este TvTunEntry sau compatibil)
            items = getattr(entry, "items", [])
            if not items:
                continue

            interval = self.interval_s(entry)
            if interval is None:
                continue

            for item in items:
                if not item.stream_url:
                    continue

                due_at = _ts(item.next_check)
                if due_at is None:
                    # Scatter first checks
                    due_at = now + self.rng.uniform(0, min(interval, 600.0))
                    item.next_check = _iso(due_at)

                if due_at <= now:
                    due.append((due_at, entry.key, item))

        due.sort()
        return [(key, item) for _due, key, item in due[:limit]]

    def due_checks(
        self,
        entries: Iterable[CatalogEntry],
        streams: _Streams,
        exclude: Iterable[str] = (),
        limit: int = 25,
    ) -> list[str]:
        if self.is_quiet():
            return []
        now = self.clock()
        skip = set(exclude) | self.inflight
        due: list[tuple[float, str]] = []

        for entry in entries:
            record = streams.get(entry.key)
            interval = self.interval_s(entry)
            if not entry.enabled or record is None or interval is None or entry.key in skip:
                continue
            if record.attempts > 0 and not record.refresh_due:
                # Stare rămasă la mijloc (aplicație închisă / captură oprită în timpul încercării).
                # Cheile cu verificare în curs sunt în `skip`, deci nu ajung aici.
                record.refresh_due = _iso(now)
                continue
            if record.refresh_due:
                continue  # e în curs de reîmprospătare: fluxul de captură decide

            due_at = _ts(record.next_check)
            if due_at is None:
                # Neprogramat încă: împrăștiem primele verificări, nu pornesc toate odată.
                due_at = now + self.rng.uniform(0, min(interval, 600.0))
                record.next_check = _iso(due_at)
            if due_at <= now:
                due.append((due_at, entry.key))

        due.sort()
        return [key for _due, key in due[:limit]]

    # ---------- rezultatul unei verificări ----------

    def on_check(self, record: StreamRecord, entry: CatalogEntry, status: str) -> str:
        """Aplică rezultatul unei verificări HTTP. Întoarce ce s-a decis:

        ok | network | outage | retry | giveup | pending | busy | off
        """
        if self.interval_s(entry) is None:
            return "off"
        if entry.key in self.inflight:
            return "busy"  # o captură e în curs; rezultatul ei se tratează separat

        if status == ST_OK:
            record.attempts = record.giveups = record.errors = 0
            record.refresh_due = ""
            self.schedule_regular(record, entry)
            return "ok"

        if status == ST_ERROR:
            # Probabil pană locală de internet: nu pornim capturi, doar reverificăm repede.
            record.errors += 1
            if record.errors < NETWORK_ERRORS_BEFORE_DEAD:
                self._set_next(record, self._retry_delay())
                return "network"
        record.errors = 0

        if not entry.embed_url:
            return self._give_up(record, entry)  # nu avem de unde reîmprospăta
        if record.refresh_due:
            return "pending"
        if record.attempts == 0:
            record.refresh_due = _iso(self.clock())  # prima încercare: imediat (cât permite ritmul)
            record.next_check = ""
            return "outage"
        return self._after_failed_attempt(record, entry)  # verificarea de după o captură a eșuat

    def _retry_delay(self) -> float:
        p = self.policy
        return self.rng.uniform(p.retry_min_s, max(p.retry_min_s, p.retry_max_s))

    def _after_failed_attempt(self, record: StreamRecord, entry: CatalogEntry) -> str:
        if record.attempts >= self.policy.max_attempts:
            return self._give_up(record, entry)
        record.refresh_due = _iso(self.clock() + self._retry_delay())
        return "retry"

    def _give_up(self, record: StreamRecord, entry: CatalogEntry) -> str:
        """Renunțăm pentru acum; pauza până la reverificare se dublează la fiecare renunțare."""
        record.giveups += 1
        record.attempts = 0
        record.refresh_due = ""
        interval = self.interval_s(entry) or self.policy.interval_min * 60.0
        backoff = min(interval * (2 ** record.giveups), self.policy.backoff_cap_h * 3600.0)
        self._set_next(record, self._jittered(max(interval, backoff)))
        return "giveup"

    # ---------- capturi (reîmprospătare cu Chrome) ----------

    def pause_remaining(self) -> float:
        return max(0.0, self.paused_until - self.clock())

    def _pause(self, minutes: float, reason: str) -> None:
        self.paused_until = self.clock() + minutes * 60.0
        self.pause_reason = reason

    def pick_refresh(
        self,
        entries: Iterable[CatalogEntry],
        streams: _Streams,
        max_inflight: int = 1,
    ) -> str | None:
        """Canalul pentru care poate porni acum o captură, sau None (ritm, plafon, pauză)."""
        now = self.clock()
        policy = self.policy

        if self.is_quiet():
            return None
        if now < self.paused_until or len(self.inflight) >= max_inflight:
            return None
        if now - self._last_start < self._gap:
            return None

        while self._starts and now - self._starts[0] > 3600:
            self._starts.popleft()
        if len(self._starts) >= policy.max_captures_per_hour:
            return None

        best: tuple[float, str] | None = None
        for entry in entries:
            record = streams.get(entry.key)
            if not entry.enabled or not entry.embed_url or record is None or entry.key in self.inflight:
                continue
            if self.interval_s(entry) is None:
                continue
            due_at = _ts(record.refresh_due)
            if due_at is not None and due_at <= now and (best is None or due_at < best[0]):
                best = (due_at, entry.key)
        return best[1] if best else None

    def mark_capture_started(self, key: str, record: StreamRecord) -> None:
        now = self.clock()
        policy = self.policy
        self._last_start = now
        self._gap = self.rng.uniform(policy.gap_min_s, max(policy.gap_min_s, policy.gap_max_s))
        self._starts.append(now)
        self.inflight.add(key)
        record.attempts += 1
        record.refresh_due = ""

    def on_capture_result(
        self, key: str, record: StreamRecord, entry: CatalogEntry, captured: bool, reason: str = ""
    ) -> str:
        """Captura s-a terminat. Dacă a prins un URL, urmează verificarea lui (on_check)."""
        self.inflight.discard(key)

        if captured:
            self.consecutive_failures = 0
            return "captured"

        self.consecutive_failures += 1
        policy = self.policy
        if reason.lower().startswith("anti-bot"):
            self._pause(policy.antibot_pause_min, "protecție anti-bot detectată pe site")
        elif self.consecutive_failures >= policy.breaker_failures:
            self._pause(policy.breaker_pause_min, f"{self.consecutive_failures} capturi eșuate la rând")
            self.consecutive_failures = 0
        return self._after_failed_attempt(record, entry)

    def abort_capture(self, key: str, record: StreamRecord | None = None) -> None:
        """Captura a fost oprită de utilizator: nu numără ca eșec, iar încercarea se restituie."""
        self.inflight.discard(key)
        if record is not None and record.attempts > 0:
            record.attempts -= 1
            record.refresh_due = _iso(self.clock())  # reia de unde a rămas când se reactivează

    def hold_fallback(self, key: str) -> None:
        """Canalul ocupă slotul Chrome și în etapa fallback; încercarea NU se numără din nou."""
        self.inflight.add(key)

    def release_fallback(self, key: str) -> None:
        """Eliberează slotul; pauza dintre capturi curge de la terminarea fallback-ului."""
        self.inflight.discard(key)
        self._last_start = self.clock()

    def note_antibot(self) -> None:
        """Semnal din afară (ex. reîmprospătarea manuală a dat peste anti-bot): pauză pentru toți."""
        self._pause(self.policy.antibot_pause_min, "protecție anti-bot detectată pe site")

    # ---------- text pentru interfață ----------

    def status_text(self, record: StreamRecord | None, entry: CatalogEntry) -> str:
        if self.interval_s(entry) is None:
            return "oprit"
        if record is None:
            return "—"

        now = self.clock()
        limit = self.policy.max_attempts

        if entry.key in self.inflight:
            return f"captură {record.attempts}/{limit}…"

        quiet_left, quiet_end = self.quiet_info()
        if quiet_left > 0:
            return f"pauză orară până la {quiet_end}"

        if record.refresh_due:
            wait = (_ts(record.refresh_due) or now) - now
            when = "în așteptare" if wait <= 0 else f"în {format_wait(wait)}"
            return f"reîncercare {record.attempts + 1}/{limit} {when}"

        if record.attempts > 0:
            return "verific…"

        due_at = _ts(record.next_check)
        if due_at is None:
            return "—"
        wait = due_at - now
        text = "acum" if wait <= 0 else f"în {format_wait(wait)}"
        if record.giveups and record.status != ST_OK:
            return f"cedat · reverific {text}"
        return text


def parse_interval_text(text: str) -> int:
    """Textul tastat de utilizator -> valoare pentru `CatalogEntry.recheck_min`.

    «» (gol) = intervalul implicit; «0» / «off» / «oprit» = fără monitorizare; «30» = 30 minute.
    Ridică ValueError pentru orice altceva.
    """
    cleaned = text.strip().lower().replace(",", ".")
    if not cleaned:
        return RECHECK_DEFAULT
    if cleaned in ("0", "off", "oprit", "nu"):
        return RECHECK_OFF
    minutes = float(cleaned)  # ValueError dacă nu e număr
    if minutes < 1:
        raise ValueError("minim 1 minut")
    return min(int(minutes), RECHECK_MAX_MIN)
