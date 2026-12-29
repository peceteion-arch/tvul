"""Adaptor pentru sursa TvTun."""

from typing import Callable, List, Optional, Tuple
from tvtester.catalog.tvtun_store import TvTunStore, TvTunEntry, MODE_LIVE
from tvtester.catalog.entries import CatalogEntry, StreamRecord
from tvtester.catalog.monitor import MonitorPolicy
from central_sync.sources.base import BaseSourceAdapter, is_valid_http_url


class TvtunAdapter(BaseSourceAdapter):
    def __init__(self, tvtun_store: TvTunStore,
                 policy_fn: Optional[Callable[[], MonitorPolicy]] = None):
        super().__init__(policy_fn=policy_fn)
        self.tvtun_store = tvtun_store

    @property
    def source_key(self) -> str:
        return "tvtun"

    @property
    def source_name(self) -> str:
        return "TvTun"

    @property
    def source_type(self) -> str:
        return "website"

    def _to_catalog_entry(self, entry: TvTunEntry) -> CatalogEntry:
        return CatalogEntry(
            key=entry.key,
            source_label=entry.display_name,
            label=entry.display_name,
            embed_url=entry.url,
            enabled=entry.enabled,
            recheck_min=entry.recheck_min,
            source_channel_id=entry.source_channel_id,
        )

    def _to_stream_record(self, entry: TvTunEntry) -> StreamRecord:
        # Maparea last_scan -> found_at este acceptată
        return StreamRecord(
            url=entry.live_url,
            referer=entry.live_referer,
            status=entry.status,
            detail=entry.detail,
            found_at=entry.last_scan,
            last_check=entry.last_check,
            last_ok=entry.last_ok,
        )

    def collect_channels(self) -> List[Tuple[CatalogEntry, List[StreamRecord]]]:
        result = []
        for entry in self.tvtun_store.entries:
            # Include only LIVE mode entries
            if entry.mode != MODE_LIVE:
                continue

            catalog_entry = self._to_catalog_entry(entry)

            # Canalele LIVE fără live_url valid se trimit cu streams=[] (ca CanaleTvNetAdapter).
            stream_record = self._to_stream_record(entry)
            if is_valid_http_url(entry.live_url):
                streams = [stream_record]
            else:
                streams = []

            result.append((catalog_entry, streams))

        return result

    def store_has_entries(self) -> bool:
        return len(self.tvtun_store.entries) > 0
