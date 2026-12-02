"""Adaptor pentru sursa TvTun."""

from typing import List, Tuple
from tvtester.catalog.tvtun_store import TvTunStore, TvTunEntry, MODE_LIVE
from tvtester.catalog.entries import CatalogEntry, StreamRecord
from central_sync.sources.base import BaseSourceAdapter, is_valid_http_url


class TvtunAdapter(BaseSourceAdapter):
    def __init__(self, tvtun_store: TvTunStore):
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

            # Nu include intrări fără live_url valid
            if not is_valid_http_url(entry.live_url):
                continue

            catalog_entry = self._to_catalog_entry(entry)
            stream_record = self._to_stream_record(entry)

            result.append((catalog_entry, [stream_record]))

        return result