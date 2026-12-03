"""
Serviciu de integrare pentru sincronizarea centrală.

Configurează registry-ul, clientul și orchestratorul central, și le expune
prin metode thread-safe. Folosește cozi thread-safe pentru log și pentru
coordinoarea workers-urilor.
"""

from __future__ import annotations

import logging
import os
import threading
import queue
import time
from datetime import datetime, timezone
from typing import Any, Optional

from central_sync.client import CentralSyncClient, SyncConfig
from central_sync.orchestrator import CentralSyncOrchestrator
from central_sync.sources.registry import SourceRegistry
from central_sync.sources.canale_tv_net import CanaleTvNetAdapter
from central_sync.sources.tvtun import TvtunAdapter

logger = logging.getLogger(__name__)


class CentralSyncService:
    """
    Gestionarea instanțelor de client, registru și orchestrator.

    Funcționează prin coalescing de workeri (un singur worker per sursă)
    și prin cozi thread-safe pentru log.
    """

    ENV_API_URL = "TVTESTER_CENTRAL_API_URL"
    ENV_BEARER_TOKEN = "TVTESTER_CENTRAL_BEARER_TOKEN"

    def __init__(self, app: Any) -> None:
        self._app = app
        self._enabled = False
        self._registry: Optional[SourceRegistry] = None
        self._client: Optional[CentralSyncClient] = None
        self._orchestrator: Optional[CentralSyncOrchestrator] = None

        # Lock pentru starea internă a serviciului
        self._lock = threading.Lock()

        # Cozi pentru coalescing (o cerere nouă la o sursă activează o resincronizare la final)
        self._pending: dict[str, bool] = {}
        # Threads active (doar pentru a le putea curăța)
        self._active_threads: set[threading.Thread] = set()
        # Coada pentru mesaje către UI (thread-safe)
        self._log_queue: "queue.Queue[tuple[str, str]]" = queue.Queue()

        self._closing = False

        self._configure()

    def _configure(self) -> None:
        api_url = os.environ.get(self.ENV_API_URL, "").strip()
        token = os.environ.get(self.ENV_BEARER_TOKEN, "").strip()

        if not api_url or not token:
            self._enabled = False
            return

        registry = SourceRegistry()
        registry.register(CanaleTvNetAdapter(self._app.catalog, self._app.streams))
        registry.register(TvtunAdapter(self._app.tvtun))

        client = CentralSyncClient(SyncConfig(api_url=api_url, bearer_token=token))
        orchestrator = CentralSyncOrchestrator(registry, client)

        self._registry = registry
        self._client = client
        self._orchestrator = orchestrator
        self._enabled = True

    @property
    def enabled(self) -> bool:
        return self._enabled

    def _is_closing(self) -> bool:
        return self._closing

    def mark_closing(self) -> None:
        """Semnalez începutul închiderii: nu se acceptă cereri noi."""
        with self._lock:
            self._closing = True

    def _queue_log(self, level: str, message: str) -> None:
        """Pune un mesaj în coada de log (thread-safe)."""
        self._log_queue.put((level, message))

    def drain_logs(self) -> list[tuple[str, str]]:
        """
        Preia toate mesajele acumulate din coada de log (apelat din UI).
        Returnează o listă de tuple (level, message).
        """
        msgs = []
        try:
            while True:
                msgs.append(self._log_queue.get_nowait())
        except queue.Empty:
            pass
        return msgs

    def _now(self) -> datetime:
        return datetime.now(timezone.utc)

    def _resolve_times(self, started_at: Optional[datetime], finished_at: Optional[datetime]) -> tuple[datetime, datetime]:
        now = self._now()
        started = started_at if started_at is not None else now
        finished = finished_at if finished_at is not None else now
        return started, finished

    def sync_source(self, source_key: str, started_at: Optional[datetime] = None, finished_at: Optional[datetime] = None) -> None:
        """
        Declanșează (sau coalescează) sincronizarea unei surse.
        Folosește coalescing: o cerere nouă nu creează un worker nou dacă există deja unul,
        ci marchează sursa ca având modificări în așteptare.
        """
        with self._lock:
            if not self._enabled or self._closing:
                return
            if self._registry is None or self._client is None:
                return

            # Dacă există deja un worker activ pentru această sursă, o marcăm ca "pending"
            # și nu pornim alt worker.
            if source_key in self._pending:
                self._pending[source_key] = True
                return

            # Marcm ca având un worker activ
            self._pending[source_key] = True

        # Pornim workerul
        thread = threading.Thread(target=self._run_sync_worker, args=(source_key, started_at, finished_at), daemon=True, name=f"central-sync-{source_key}")
        with self._lock:
            self._active_threads.add(thread)
        thread.start()

    def _run_sync_worker(self, source_key: str, started_at: Optional[datetime], finished_at: Optional[datetime]) -> None:
        """Worker-ul de sincronizare pentru o sursă. Rulează într-un thread separat."""
        try:
            # Verificăm dacă s-a declanșat închiderea
            if self._is_closing():
                return

            started, finished = self._resolve_times(started_at, finished_at)

            # Construim payload-ul
            if self._registry is None or self._client is None:
                return
            adapter = self._registry.get(source_key)
            payload = adapter.build_payload(started, finished)

            # Trimitem payload-ul
            self._client.send_sync_payload(payload)
            self._queue_log("INFO", f"Sincronizare finalizată pentru {source_key}.")
        except Exception as exc:  # noqa: BLE001
            # Erorile nu opresc aplicația
            self._queue_log("ERROR", f"Eroare la sincronizarea {source_key}: {exc}")
        finally:
            # Eliberăm slot-ul, dar verificăm dacă s-au adăugat modificări noi în așteptare
            with self._lock:
                self._active_threads.discard(threading.current_thread())
                resync = self._pending.pop(source_key, False)
            # Dacă a existat o cerere nouă în timpul sincronizării, o re-executăm cu starea actualizată
            if resync:
                self._run_sync_worker(source_key, None, None)

    def wait_pending(self, timeout: float = 5.0) -> None:
        """
        Așteaptă finalizarea workerilor în curs, dar nu blochează UI.
        Folosește timeout pentru a se închide aplicația corect.
        """
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            with self._lock:
                threads = [t for t in self._active_threads if t.is_alive()]
            for t in threads:
                t.join(timeout=0.1)
            with self._lock:
                still_alive = any(t.is_alive() for t in threads)
                self._active_threads = {t for t in self._active_threads if t.is_alive()}
            if not still_alive:
                break
            time.sleep(0.1)
