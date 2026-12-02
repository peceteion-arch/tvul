"""Builder pentru payload-ul JSON ce va fi trimis către API-ul central."""

import json
import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional

class PayloadBuilder:
    def __init__(self, scan_id: Optional[str] = None):
        self.scan_id = scan_id or str(uuid.uuid4())
        self.schema_version = 1
        self.scanner_version = "3.2.4" # Versiunea curentă, extrasă din commits
        self.started_at: Optional[datetime] = None
        self.finished_at: Optional[datetime] = None
        self.source = {"key": "", "name": "", "type": ""}
        self.channels: List[Dict[str, Any]] = []

    def set_scanner_info(self, version: str):
        self.scanner_version = version

    def set_source(self, key: str, name: str, source_type: str):
        self.source = {"key": key, "name": name, "type": source_type}

    def set_timing(self, started_at: datetime, finished_at: datetime):
        self.started_at = started_at
        self.finished_at = finished_at

    def add_channel(self, name: str, tvg_id: str, tvg_name: str, streams: List[Dict[str, Any]]):
        self.channels.append({
            "name": name,
            "tvg_id": tvg_id,
            "tvg_name": tvg_name,
            "streams": streams
        })

    def build(self) -> str:
        data = {
            "schema_version": self.schema_version,
            "scan_id": self.scan_id,
            "scanner_version": self.scanner_version,
            "source": self.source,
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "finished_at": self.finished_at.isoformat() if self.finished_at else None,
            "channels": self.channels
        }
        return json.dumps(data, indent=2)
