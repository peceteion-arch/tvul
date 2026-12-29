"""Asamblarea engine-ului: nucleul + mixin-urile de engine + mixin-urile surselor.

Ordinea contează (MRO): sursele vin primele, ca să poată suprascrie hook-urile
din `SnifferMixin` (`_on_json_response`, `_on_manifest_found`).

Pentru o sursă nouă: scrie `sources/<nume>.py` (clasă mixin), adaug-o în
`SOURCE_MIXINS` și apelează `_init_<nume>_state()` în `__init__` dacă are stare.
"""

from __future__ import annotations

import queue

from .engine import AntiDevtoolsMixin, BrowserCore, PlayerMixin, SnifferMixin
from .engine.fallback import FallbackMixin
from .engine.recorder import RecorderMixin
from .models import Event
from .sources import CanaleTvMixin, TvTunMixin

SOURCE_MIXINS = (CanaleTvMixin, TvTunMixin)


class BrowserEngine(
    RecorderMixin,  # primul: refuză operațiile automate cât timp se înregistrează
    CanaleTvMixin,
    TvTunMixin,
    FallbackMixin,
    PlayerMixin,
    AntiDevtoolsMixin,
    SnifferMixin,
    BrowserCore,
):
    """Engine complet: ce folosește interfața."""

    def __init__(self, events: "queue.Queue[Event]") -> None:
        BrowserCore.__init__(self, events)
        self._init_tvtun_state()
