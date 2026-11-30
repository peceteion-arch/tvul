"""Pauza orară: un interval din zi în care NU rulează nicio operație automată.

Logică pură, fără UI. Ceasul e al calculatorului (ora locală). Intervalul poate trece de
miezul nopții (22:00-06:00). Începutul e inclusiv, sfârșitul exclusiv: la 06:00 fix pauza s-a terminat.

Se aplică doar operațiilor AUTOMATE (verificări, reîmprospătări, scanări programate).
Ce pornești tu manual, cu un click, rulează oricând.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta

MINUTES_PER_DAY = 24 * 60
DEFAULT_START = "00:00"
DEFAULT_END = "06:00"

_CLOCK_RE = re.compile(r"^\s*(\d{1,2})(?::?(\d{2}))?\s*$")


def parse_clock(text: str) -> int:
    """«6», «6:30», «06:30», «0630» -> minute de la miezul nopții. ValueError dacă e invalid."""
    match = _CLOCK_RE.match(text or "")
    if not match:
        raise ValueError(f"oră invalidă: {text!r}")
    hours, minutes = int(match.group(1)), int(match.group(2) or 0)
    if hours > 23 or minutes > 59:
        raise ValueError(f"oră invalidă: {text!r}")
    return hours * 60 + minutes


def format_clock(minutes: int) -> str:
    minutes %= MINUTES_PER_DAY
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


@dataclass(frozen=True)
class QuietHours:
    enabled: bool = False
    start_min: int = 0
    end_min: int = 6 * 60

    @property
    def active(self) -> bool:
        """Pauza are efect doar dacă e activată și intervalul nu e gol (început = sfârșit)."""
        return self.enabled and self.start_min != self.end_min

    @property
    def label(self) -> str:
        return f"{format_clock(self.start_min)}–{format_clock(self.end_min)}"

    @property
    def end_label(self) -> str:
        return format_clock(self.end_min)

    def _minute_of_day(self, ts: float) -> int:
        moment = datetime.fromtimestamp(ts)
        return moment.hour * 60 + moment.minute

    def is_quiet(self, ts: float) -> bool:
        if not self.active:
            return False
        now = self._minute_of_day(ts)
        if self.start_min < self.end_min:
            return self.start_min <= now < self.end_min
        return now >= self.start_min or now < self.end_min  # trece de miezul nopții

    def seconds_left(self, ts: float) -> float:
        """Secunde până se termină pauza curentă (0 dacă nu suntem în pauză)."""
        if not self.is_quiet(ts):
            return 0.0
        now = datetime.fromtimestamp(ts)
        end = now.replace(hour=self.end_min // 60, minute=self.end_min % 60, second=0, microsecond=0)
        if end <= now:
            end += timedelta(days=1)
        return max(0.0, (end - now).total_seconds())


def quiet_from_settings(settings) -> QuietHours:
    """Construiește pauza din setări; valorile stricate (JSON editat de mână) cad pe implicit."""
    try:
        start = parse_clock(settings.quiet_start)
    except ValueError:
        start = parse_clock(DEFAULT_START)
    try:
        end = parse_clock(settings.quiet_end)
    except ValueError:
        end = parse_clock(DEFAULT_END)
    return QuietHours(enabled=bool(settings.quiet_enabled), start_min=start, end_min=end)
