"""Setări modificabile de utilizator, salvate în settings.json."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, fields
from pathlib import Path

from .catalog.quiet import DEFAULT_END, DEFAULT_START, parse_clock
from .config import DEFAULT_EPG_URL, LEGACY_EPG_URLS, MAIN_URL, SETTINGS_FILE

# Limite pentru reîmprospătarea cu Chrome (fiecare canal = un tab; prea multe blochează PC-ul).
REFRESH_PARALLEL_MAX = 6
REFRESH_TIMEOUT_MIN_S = 15.0
REFRESH_TIMEOUT_MAX_S = 180.0


@dataclass
class Settings:
    main_url: str = MAIN_URL
    epg_url: str = DEFAULT_EPG_URL
    epg_max_age_h: float = 12.0        # reîmprospătare automată la pornire dacă e mai veche
    recheck_workers: int = 12
    recheck_timeout_s: float = 10.0
    refresh_parallel: int = 2           # câte canale (taburi) se reîmprospătează simultan
    refresh_timeout_s: float = 45.0     # timp maxim per canal; apoi tabul se închide și trece la următorul
    # --- monitorizare automată (recheck periodic + reîmprospătare politicoasă) ---
    monitor_enabled: bool = False
    monitor_interval_min: int = 15      # interval implicit; se poate suprascrie per canal
    monitor_max_attempts: int = 3       # reîmprospătări maxime per avarie
    monitor_retry_min_s: int = 60       # pauză aleatorie între încercări: de la ...
    monitor_retry_max_s: int = 120      # ... până la
    monitor_gap_min_s: int = 20         # pauză aleatorie între PORNIRILE a două capturi (anti-bot)
    monitor_gap_max_s: int = 60
    monitor_max_captures_per_hour: int = 30
    # --- pauza orară: nicio operație AUTOMATĂ în acest interval (ora locală) ---
    quiet_enabled: bool = False
    quiet_start: str = "00:00"
    quiet_end: str = "06:00"
    # --- tabul TvTun: scanare programată (același mecanism ca la Playlist, buget separat) ---
    tvtun_monitor_enabled: bool = False
    tvtun_interval_min: int = 60        # interval implicit de scanare; se poate suprascrie per canal
    export_only_ok: bool = False        # exportă doar streamurile verificate "ok"
    export_max_age_h: float = 0.0       # 0 = fără limită de vechime a verificării
    export_groups: bool = True          # scrie group-title în playlist
    last_dir: str = ""                  # ultimul director folosit la export/import
    theme: str = ""                     # numele temei (gol = implicită); vezi ui/theme.py

    @classmethod
    def load(cls, path: Path = SETTINGS_FILE) -> "Settings":
        settings = cls()
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return settings
        if not isinstance(raw, dict):
            return settings

        for item in fields(cls):
            if item.name not in raw:
                continue
            default = getattr(settings, item.name)
            value = raw[item.name]
            # Acceptăm doar tipul așteptat (un fișier editat de mână poate fi greșit).
            if isinstance(default, bool):
                if isinstance(value, bool):
                    setattr(settings, item.name, value)
            elif isinstance(default, (int, float)):
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    setattr(settings, item.name, type(default)(value))
            elif isinstance(value, str):
                setattr(settings, item.name, value)
        if settings.epg_url in LEGACY_EPG_URLS or not settings.epg_url.strip():
            settings.epg_url = DEFAULT_EPG_URL  # vechiul implicit nu e o alegere a utilizatorului
        settings.recheck_workers = max(1, min(64, settings.recheck_workers))
        settings.recheck_timeout_s = max(2.0, min(60.0, settings.recheck_timeout_s))
        settings.refresh_parallel = max(1, min(REFRESH_PARALLEL_MAX, settings.refresh_parallel))
        settings.refresh_timeout_s = max(
            REFRESH_TIMEOUT_MIN_S, min(REFRESH_TIMEOUT_MAX_S, settings.refresh_timeout_s)
        )
        settings.monitor_interval_min = max(1, min(7 * 24 * 60, settings.monitor_interval_min))
        settings.monitor_max_attempts = max(1, min(5, settings.monitor_max_attempts))
        settings.monitor_retry_min_s = max(10, min(3600, settings.monitor_retry_min_s))
        settings.monitor_retry_max_s = max(settings.monitor_retry_min_s,
                                           min(3600, settings.monitor_retry_max_s))
        settings.monitor_gap_min_s = max(3, min(600, settings.monitor_gap_min_s))
        settings.monitor_gap_max_s = max(settings.monitor_gap_min_s, min(900, settings.monitor_gap_max_s))
        settings.monitor_max_captures_per_hour = max(1, min(240, settings.monitor_max_captures_per_hour))
        settings.tvtun_interval_min = max(1, min(7 * 24 * 60, settings.tvtun_interval_min))
        for name, default in (("quiet_start", DEFAULT_START), ("quiet_end", DEFAULT_END)):
            try:
                parse_clock(getattr(settings, name))
            except ValueError:
                setattr(settings, name, default)   # oră stricată în JSON: revine la implicit
        return settings

    def save(self, path: Path = SETTINGS_FILE) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(
            json.dumps(asdict(self), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp, path)
