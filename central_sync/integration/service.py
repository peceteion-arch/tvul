"""
Serviciu de integrare pentru sincronizarea centrală.

Configurează registry-ul, clientul și orchestratorul central, și le expune
prin metode care se pot folosi în threaduri de fundal (fără a bloca UI).
"""

from __future__ import annotations

import logging
import os
import threading
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from central_sync.client import CentralSyncClient, SyncConfig
from central_sync.orchestrator import CentralSyncOrchestrator
from central_sync.sources.registry import SourceRegistry
from central_sync.sources.base import BaseSourceAdapter

logger = logging.getLogger(__name__)


class CentralSyncService:
    """
    Gestionarea instanțelor de client, registru și orchestrator.

    Dacă configurația (URL + token) lipsește, serviciul se dezactivează
    în tăcere și nu afectează funcționarea restului aplicației.
    """

    ENV_API_URL = "TVTESTER_CENTRAL_API_URL"
    ENV_BEARER_TOKEN = "TVTESTER_CENTRAL_BEARER_TOKEN"

    def __init__(self, app: Any) -> None:
        self._app = app
        self._enabled = False
        self._registry: Optional[SourceRegistry] = None
        self._client: Optional[CentralSyncClient] = None
        self._orchestrator: Optional[CentralSyncOrchestrator] = None
        self._lock = threading.Lock()
        self._threads: list[threading.Thread] = []

        self._configure()

    def _configure(self) -> None:
        api_url = os.environ.get(self.ENV_API_URL, "").strip()
        token = os.environ.get(self.ENV_BEARER_TOKEN, "").strip()

        if not api_url or not token:
            self._enabled = False
            self._registry = None
            self._client = None
            self._orchestrator = None
            return

        registry = SourceRegistry()
        registry.register(
            __import__("central_sync.sources.canale_tv_net", fromlist=["CanaleTvNetAdapter"]).CanaleTvNetAdapter(
                self._app.catalog, self._app.streams
            )
        )
        registry.register(
            __import__("central_sync.sources.tvtun", fromlist=["TvtunAdapter"]).TvtunAdapter(
                self._app.tvtun
            )
        )

        client = CentralSyncClient(SyncConfig(api_url=api_url, bearer_token=token))
        orchestrator = CentralSyncOrchestrator(registry, client)

        self._registry = registry
        self._client = client
        self._orchestrator = orchestrator
        self._enabled = True

    @property
    def enabled(self) -> bool:
        return self._enabled

    def is_configured(self) -> bool:
        """Verifică dacă configurația există (fără a o reîncărca)."""
        api_url = os.environ.get(self.ENV_API_URL, "").strip()
        token = os.environ.get(self.ENV_BEARER_TOKEN, "").strip()
        return bool(api_url and token)

    def _now(self) -> datetime:
        return datetime.now(timezone.utc)

    def _resolve_times(self, started_at: Optional[datetime], finished_at: Optional[datetime]) -> tuple[datetime, datetime]:
        now = self._now()
        started = started_at if started_at is not None else now
        finished = finished_at if finished_at is not None else now
        return started, finished

    def sync_source(self, source_key: str, started_at: Optional[datetime] = None, finished_at: Optional[datetime] = None) -> None:
        """Declanșează sincronizarea unei singure surse (fără a afecta scannerul local)."""
        with self._lock:
            if not self._enabled or self._orchestrator is None or self._registry is None:
                return
            registry = self._registry
            client = self._client
            app = self._app

        started, finished = self._resolve_times(started_at, finished_at)

        def _work() -> None:
            try:
                adapter = registry.get(source_key)
                payload = adapter.build_payload(started, finished)
                client.send_sync_payload(payload)
                app.log_line("INFO", f"Sincronizare finalizată pentru {source_key}.")
            except Exception as exc:  # noqa: BLE001
                # Erorile API nu trebuie să oprească scannerul local.
                app.log_line("ERROR", f"Eroare la sincronizarea {source_key}: {exc}")

        thread = threading.Thread(target=_work, name=f"central-sync-{source_key}", daemon=True)
        with self._lock:
            self._threads.append(thread)
        thread.start()

    def sync_all(self, started_at: Optional[datetime] = None, finished_at: Optional[datetime] = None, scan_id: Optional[str] = None) -> None:
        """Trimite payload-urile pentru toate sursele (într-un singur thread de fundal)."""
        with self._lock:
            if not self._enabled or self._orchestrator is None:
                return
            orchestrator = self._orchestrator
            app = self._app

        started, finished = self._resolve_times(started_at, finished_at)

        def _work() -> None:
            try:
                result = orchestrator.sync_all(started, finished, scan_id=scan_id)
                app.log_line("INFO", f"Sincronizare centrală finalizată ({len(result)} surse).")
            except Exception as exc:  # noqa: BLE001
                app.log_line("ERROR", f"Eroare la sincronizarea centrală: {exc}")

        thread = threading.Thread(target=_work, name="central-sync-all", daemon=True)
        with self._lock:
            self._threads.append(thread)
        thread.start()

    def wait_pending(self, timeout: float = 5.0) -> None:
        """Așteaptă finalizarea threadurilor de sincronizare în curs (limitat la `timeout`)."""
        with self._lock:
            threads = list(self._threads)

        deadline = threading.Event()
        import time
        start = time.monotonic()
        for thread in threads:
            if not thread.is_alive():
                continue
            remaining = max(0.0, timeout - (time.monotonic() - start))
            thread.join(timeout=remaining)
        # Curățăm threadurile finalizate
        with self._lock:
            self._threads = [t for t in self._threads if t.is_alive()]
