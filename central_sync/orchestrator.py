"""
Orchestrator pentru sincronizarea centralizată a surselor.
"""

import logging
from typing import Any, Dict, Optional

from central_sync.client import CentralSyncClient, SyncConfig
from central_sync.sources.registry import SourceRegistry
from central_sync.sources.base import BaseSourceAdapter

logger = logging.getLogger(__name__)


class CentralSyncOrchestrator:
    """
    Orchestrează trimiterea payload-urilor către API-ul central.
    
    Folosește o instanță unică de client pentru toate sursele înregistrate.
    Fiecare sursă produce un payload independent.
    """

    def __init__(self, registry: SourceRegistry, client: CentralSyncClient):
        if not isinstance(registry, SourceRegistry):
            raise TypeError("registry must be a SourceRegistry instance")
        if not isinstance(client, CentralSyncClient):
            raise TypeError("client must be a CentralSyncClient instance")

        self._registry = registry
        self._client = client

    def sync_all(self, started_at, finished_at, scan_id: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
        """
        Sincronizează toate sursele din registru.
        
        Args:
            started_at: Momentul începerii scanării
            finished_at: Momentul terminării scanării
            scan_id: ID-ul scanării (opțional, același pentru toate sursele)
            
        Returns:
            Dicționar indexat după source_key, conținând răspunsul serverului pentru fiecare sursă.
        """
        result: Dict[str, Dict[str, Any]] = {}
        
        adapters = self._registry.list_adapters()
        
        for adapter in adapters:
            logger.debug("Building payload for source: %s", adapter.source_key)
            
            payload = adapter.build_payload(started_at, finished_at, scan_id=scan_id)
            
            logger.debug("Sending payload for source: %s", adapter.source_key)
            response = self._client.send_sync_payload(payload)
            
            result[adapter.source_key] = response
            
        return result