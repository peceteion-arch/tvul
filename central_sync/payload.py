"""Builder pentru payload-ul JSON ce va fi trimis către API-ul central."""

import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from tvtester.catalog.entries import CatalogEntry, StreamRecord
from tvtester import __version__ as SCANNER_VERSION

class PayloadBuilder:
    def __init__(self, scan_id: Optional[str] = None):
        if scan_id is not None and not isinstance(scan_id, str):
            raise TypeError("scan_id must be a string")
        self.scan_id = scan_id or str(uuid.uuid4())
        self.schema_version = 1
        self.started_at: Optional[datetime] = None
        self.finished_at: Optional[datetime] = None
        self.source = {"key": "", "name": "", "type": ""}
        self.channels: List[Dict[str, Any]] = []

    def set_source(self, key: str, name: str, source_type: str):
        if not key or not name or not source_type:
            raise ValueError("Source key, name and type are required.")
        self.source = {"key": key, "name": name, "type": source_type}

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

    def add_channel(self, entry: CatalogEntry, streams: List[StreamRecord]):
        if not isinstance(entry, CatalogEntry):
            raise TypeError("entry must be a CatalogEntry")
        if not isinstance(streams, list):
            raise TypeError("streams must be a list of StreamRecord")
            
        if not entry.key or not entry.label:
            raise ValueError("Canal invalid: cheie sau nume lipsă.")
            
        channel_data = {
            "source_channel_id": entry.key,
            "name": entry.label,
            "tvg_id": entry.tvg_id,
            "tvg_name": entry.tvg_name,
            "group": entry.group,
            "embed_url": entry.embed_url,
            "streams": [self._format_stream(s) for s in streams]
        }
        self.channels.append(channel_data)

    def _format_stream(self, s: StreamRecord) -> Dict[str, Any]:
        if not isinstance(s, StreamRecord):
            raise TypeError("stream must be a StreamRecord")
        if not s.url:
            raise ValueError("Stream URL is required")
            
        return {
            "url": s.url,
            "referer": s.referer,
            "status": s.status,
            "detail": s.detail,
            "found_at": s.found_at,
            "last_check": s.last_check,
            "last_ok": s.last_ok
        }

    def build_dict(self) -> Dict[str, Any]:
        if not self.started_at or not self.finished_at:
            raise ValueError("Timing incomplete (started_at/finished_at missing).")
        
        if not self.source["key"] or not self.source["name"]:
            raise ValueError("Source information incomplete.")

        return {
            "schema_version": self.schema_version,
            "scan_id": self.scan_id,
            "scanner_version": SCANNER_VERSION,
            "source": self.source,
            "started_at": self.started_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "finished_at": self.finished_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "channels": self.channels
        }
