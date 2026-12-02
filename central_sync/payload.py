"""Builder pentru payload-ul JSON ce va fi trimis către API-ul central."""

from datetime import datetime
from typing import Any, Dict, List, Optional
from tvtester.catalog.entries import CatalogEntry, StreamRecord

class PayloadBuilder:
    def __init__(self, scan_id: Optional[str] = None):
        self.scan_id = scan_id or str(uuid.uuid4())
        self.schema_version = 1
        self.started_at: Optional[datetime] = None
        self.finished_at: Optional[datetime] = None
        self.source = {"key": "", "name": "", "type": ""}
        self.channels: List[Dict[str, Any]] = []

    def set_source(self, key: str, name: str, source_type: str):
        self.source = {"key": key, "name": name, "type": source_type}

    def set_timing(self, started_at: datetime, finished_at: datetime):
        self.started_at = started_at
        self.finished_at = finished_at

    def add_channel(self, entry: CatalogEntry, streams: List[StreamRecord]):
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
            raise ValueError("Timing incomplete.")
        
        return {
            "schema_version": self.schema_version,
            "scan_id": self.scan_id,
            "source": self.source,
            "started_at": self.started_at.isoformat() + "Z",
            "finished_at": self.finished_at.isoformat() + "Z",
            "channels": self.channels
        }
