"""Lista taburilor aplicației, în ordinea afișării.

Pentru un tab nou: scrie o clasă derivată din `BaseTab` și adaug-o aici.
"""

from .base import BaseTab
from .embed import EmbedTab
from .playlist import PlaylistTab
from .tvtun import TvTunTab

TAB_CLASSES: tuple[type[BaseTab], ...] = (EmbedTab, TvTunTab, PlaylistTab)

__all__ = ["BaseTab", "EmbedTab", "PlaylistTab", "TvTunTab", "TAB_CLASSES"]
