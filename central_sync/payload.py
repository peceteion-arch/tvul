"""Builder pentru payload-ul JSON ce va fi trimis către API-ul central."""

import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from tvtester.catalog.entries import CatalogEntry, StreamRecord
from tvtester import __version__ as SCANNER_VERSION


def _null_if_blank(value: Optional[str]) -> Optional[str]:
    """Împăcă schema centrală: câmpurile text/timestamp acceptă șir sau `None`, dar NU șirul gol.

    Serverul (PayloadValidator) respinge cu HTTP 400 un payload în care un timestamp
    (`found_at`, `last_check`, `last_ok`) e `""`. Transformăm golurile în `None` la sursă.
    """
    if not isinstance(value, str):
        return value
    value = value.strip()
    return value if value else None


class PayloadBuilder:
    def __init__(self, scan_id: Optional[str] = None):
        if scan_id is not None:
            if not isinstance(scan_id, str):
                raise TypeError("scan_id must be a string")
            if not scan_id.strip():
                raise ValueError("scan_id cannot be empty or blank")
            if scan_id != scan_id.strip():
                raise ValueError("scan_id cannot contain leading or trailing spaces")
        self._scan_id = scan_id or str(uuid.uuid4())
        self.schema_version = 1
        self.started_at: Optional[datetime] = None
        self.finished_at: Optional[datetime] = None
        self.source = {"key": "", "name": "", "type": ""}
        self.channels: List[Dict[str, Any]] = []

    @property
    def scan_id(self) -> str:
        return self._scan_id

    def set_source(self, key: str, name: str, source_type: str):
        if not isinstance(key, str):
            raise TypeError("Source key must be a string")
        if not key.strip():
            raise ValueError("Source key cannot be empty or blank")

        if not isinstance(name, str):
            raise TypeError("Source name must be a string")
        if not name.strip():
            raise ValueError("Source name cannot be empty or blank")

        if not isinstance(source_type, str):
            raise TypeError("Source type must be a string")
        if not source_type.strip():
            raise ValueError("Source type cannot be empty or blank")

        self.source = {
            "key": key.strip(),
            "name": name.strip(),
            "type": source_type.strip()
        }

    def _validate_datetime(self, dt: datetime, name: str):
        if not isinstance(dt, datetime):
            raise TypeError(f"{name} must be a datetime object")
        if dt.tzinfo is None or dt.tzinfo.utcoffset(dt) is None:
            raise ValueError(f"{name} must have an explicit timezone (naive datetime rejected).")

    def set_timing(self, started_at: datetime, finished_at: datetime):
        self._validate_datetime(started_at, "started_at")
        self._validate_datetime(finished_at, "finished_at")
        
        if finished_at < started_at:
            raise ValueError("finished_at cannot be before started_at.")
            
        self.started_at = started_at.astimezone(timezone.utc)
        self.finished_at = finished_at.astimezone(timezone.utc)

    def add_channel(self, entry: CatalogEntry, streams: List[StreamRecord], refresh_every_min: Optional[int] = None):
        if not isinstance(entry, CatalogEntry):
            raise TypeError("entry must be a CatalogEntry")
        if not isinstance(streams, list):
            raise TypeError("streams must be a list")
            
        if not isinstance(entry.key, str):
            raise TypeError("entry.key must be a string")
        if not entry.key.strip():
            raise ValueError("entry.key cannot be empty or blank")
            
        if not isinstance(entry.label, str):
            raise TypeError("entry.label must be a string")
        if not entry.label.strip():
            raise ValueError("entry.label cannot be empty or blank")

        # Verificăm tipurile înainte de a începe construcția payload-ului canalului
        for s in streams:
            if not isinstance(s, StreamRecord):
                raise TypeError("All streams must be StreamRecord objects")

        channel_data = {
            # NOTA: source_channel_key este cheia locala a catalogului (CatalogEntry.key).
            # Nu este un identificator nativ garantat al sursei si poate fi afectat de deduplicare locala.
            # Identificatorul nativ (ex. ID-ul intern de pe site-ul sursa) nu este inca prezent in modele.
            "source_channel_key": entry.key,
            # UUID v4 persistent; se trimite în paralel cu cheia, pentru compatibilitate.
            "source_channel_id": entry.source_channel_id,
            "name": entry.label,
            "tvg_id": entry.tvg_id,
            "tvg_name": entry.tvg_name,
            "group": entry.group,
            "embed_url": entry.embed_url,
            "streams": [self._format_stream(s) for s in streams]
        }
        if refresh_every_min is not None:
            channel_data["refresh_every_min"] = refresh_every_min
        self.channels.append(channel_data)

    def _format_stream(self, s: StreamRecord) -> Dict[str, Any]:
        if not isinstance(s, StreamRecord):
            raise TypeError("stream must be a StreamRecord")
        if not isinstance(s.url, str):
            raise TypeError("stream.url must be a string")
        if not s.url.strip():
            raise ValueError("Stream URL is required and cannot be blank")
            
        referer = _null_if_blank(s.referer)
        detail = _null_if_blank(s.detail)
        # Timestampurile (found_at/last_check/last_ok) trebuie să fie ISO 8601 UTC valid SAU null;
        # serverul respinge șirul gol "" (HTTP 400 pe tot payload-ul).
        found_at = _null_if_blank(s.found_at)
        last_check = _null_if_blank(s.last_check)
        last_ok = _null_if_blank(s.last_ok)

        return {
            "url": s.url.strip(),
            "referer": referer,
            "status": s.status,
            "detail": detail,
            "found_at": found_at,
            "last_check": last_check,
            "last_ok": last_ok
        }

    def build_dict(self) -> Dict[str, Any]:
        if not self.started_at or not self.finished_at:
            raise ValueError("Timing incomplete (started_at/finished_at missing).")
        
        # Validăm din nou sursa pentru a preveni modificări externe directe
        src = self.source
        if not isinstance(src, dict):
            raise TypeError("Source must be a dictionary")
            
        for field in ("key", "name", "type"):
            val = src.get(field)
            if not isinstance(val, str):
                raise TypeError(f"Source {field} must be a string")
            if not val.strip():
                raise ValueError(f"Source {field} cannot be empty or blank")

        return {
            "schema_version": self.schema_version,
            "scan_id": self.scan_id,
            "scanner_version": SCANNER_VERSION,
            "source": {
                "key": src["key"].strip(),
                "name": src["name"].strip(),
                "type": src["type"].strip()
            },
            "started_at": self.started_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "finished_at": self.finished_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "channels": self.channels
        }
