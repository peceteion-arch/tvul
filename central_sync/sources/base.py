"""Contractul comun pentru adaptoarele de sursă."""

from abc import ABC, abstractmethod
from typing import List, Tuple
from urllib.parse import urlparse
from tvtester.catalog.entries import CatalogEntry, StreamRecord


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
            builder.add_channel(entry, streams)

        return builder.build_dict()