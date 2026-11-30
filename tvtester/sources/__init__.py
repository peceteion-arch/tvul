"""Surse de canale. Fiecare sursă adaugă metode engine-ului printr-o clasă mixin."""

from .canale_tv import CanaleTvMixin
from .tvtun import TvTunMixin

__all__ = ["CanaleTvMixin", "TvTunMixin"]
