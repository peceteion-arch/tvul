"""Contractul comun pentru adaptoarele de sursă."""

from abc import ABC, abstractmethod
from typing import Callable, List, Optional, Tuple
from urllib.parse import urlparse
from tvtester.catalog.entries import RECHECK_OFF, CatalogEntry, StreamRecord
from tvtester.catalog.monitor import MonitorPolicy


def is_valid_http_url(url: str) -> bool:
    """Verifică dacă un URL este HTTP/HTTPS valid."""
    if not isinstance(url, str) or not url.strip():
        return False
    try:
        parsed = urlparse(url.strip())
        if parsed.scheme not in ("http", "https"):
            return False
        if not parsed.hostname:
            return False
        if parsed.port is not None and (parsed.port < 1 or parsed.port > 65535):
            return False
        return True
    except (ValueError, AttributeError):
        return False


class BaseSourceAdapter(ABC):
    """Interfața abstractă pentru un adaptor de sursă."""

    def __init__(self, policy_fn: Optional[Callable[[], MonitorPolicy]] = None) -> None:
        """`policy_fn` — o funcție care întoarce politica monitorului curentă pentru această sursă.
        Se folosește pentru a rezolva intervalul efectiv de reverificare atunci când
        `recheck_min == 0` (implicit: folosește `policy.interval_min`).
        """
        self._policy_fn = policy_fn

    @property
    @abstractmethod
    def source_key(self) -> str:
        """Identificatorul unic al sursei."""

    @property
    @abstractmethod
    def source_name(self) -> str:
        """Numele afișat al sursei."""

    @property
    @abstractmethod
    def source_type(self) -> str:
        """Tipul sursei (ex: website, api)."""

    @abstractmethod
    def collect_channels(self) -> List[Tuple[CatalogEntry, List[StreamRecord]]]:
        """
        Colectează canalele sursei.

        Returns:
            O listă de tupluri (CatalogEntry, listă de StreamRecord-uri).
        """

    def refresh_every_min_for(self, entry: CatalogEntry) -> Optional[int]:
        """Intervalul efectiv de reverificare pentru canalul dat (minute, clamped 1..10080).

        - `recheck_min > 0`  → valoarea sa
        - `recheck_min == 0` → intervalul implicit din politica monitorului (`policy.interval_min`)
        - `recheck_min < 0`  (RECHECK_OFF) → None (canal oprit, nu se trimite nimic)

        Dacă nu există policy_fn, intervalul implicit nu se poate rezolva → întoarce None.
        """
        if entry.recheck_min == RECHECK_OFF:
            return None
        if entry.recheck_min > 0:
            interval = entry.recheck_min
        else:
            # recheck_min == 0: folosește intervalul implicit din politica monitorului
            if self._policy_fn is None:
                return None
            interval = int(self._policy_fn().interval_min)
        # Clamp 1..10080 (limita acceptată de server)
        return max(1, min(10080, int(interval)))

    def store_has_entries(self) -> bool:
        """True dacă store-ul local al sursei conține cel puțin o intrare.

        Folosit de garda de snapshot gol: un payload cu 0 canale nu trebuie trimis
        dacă store-ul local are intrări — ar marca toate canalele existente ca missing.
        """
        return False

    def build_payload(self, started_at, finished_at, scan_id=None):
        """
        Construiește un payload complet pentru această sursă.

        Args:
            started_at: Momentul începerii scanării
            finished_at: Momentul terminării scanării
            scan_id: ID-ul scanării (opțional)

        Returns:
            Dicționarul payload-generat (build_dict).
        """
        from central_sync.payload import PayloadBuilder

        builder = PayloadBuilder(scan_id=scan_id)
        builder.set_source(self.source_key, self.source_name, self.source_type)
        builder.set_timing(started_at, finished_at)

        for entry, streams in self.collect_channels():
            refresh = self.refresh_every_min_for(entry)
            builder.add_channel(entry, streams, refresh_every_min=refresh)

        return builder.build_dict()
