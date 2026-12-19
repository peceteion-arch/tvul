"""Adaptor pentru sursa Canale-TV.net."""

from typing import Callable, List, Optional, Tuple
from tvtester.catalog.store import Catalog, StreamStore
from tvtester.catalog.entries import CatalogEntry, StreamRecord
from tvtester.catalog.monitor import MonitorPolicy
from central_sync.sources.base import BaseSourceAdapter, is_valid_http_url


class CanaleTvNetAdapter(BaseSourceAdapter):
    def __init__(self, catalog: Catalog, stream_store: StreamStore,
                 policy_fn: Optional[Callable[[], MonitorPolicy]] = None):
        super().__init__(policy_fn=policy_fn)
        self.catalog = catalog
        self.stream_store = stream_store

    @property
    def source_key(self) -> str:
        return "canale_tv_net"

    @property
    def source_name(self) -> str:
        return "Canale-TV.net"

    @property
    def source_type(self) -> str:
        return "website"

    def collect_channels(self) -> List[Tuple[CatalogEntry, List[StreamRecord]]]:
        result = []
        for entry in self.catalog.entries:
            # Include only entries with valid embed_url
            if not is_valid_http_url(entry.embed_url):
                continue

            # Nu exclude canalele doar pentru că enabled este False
            # Cautăm streamul prin cheia existentă
            stream_record = self.stream_store.get(entry.key)

            streams = [stream_record] if stream_record else []
            result.append((entry, streams))

        return result

    def store_has_entries(self) -> bool:
        return len(self.catalog.entries) > 0
