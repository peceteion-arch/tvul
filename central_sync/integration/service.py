"""
Serviciu de integrare pentru sincronizarea centrală.

Implementează coalescing-ul cererilor (cel mult o resincronizare planificată
în timpul execuției) și thread-safety pentru logging.
"""

from __future__ import annotations

import logging
import os
import threading
import queue
from datetime import datetime, timezone
from typing import Any, Optional, Dict

from central_sync.client import CentralSyncClient, SyncConfig
from central_sync.orchestrator import CentralSyncOrchestrator
from central_sync.sources.registry import SourceRegistry
from central_sync.sources.canale_tv_net import CanaleTvNetAdapter
from central_sync.sources.tvtun import TvtunAdapter
from tvtester.catalog.monitor import policy_from_settings

logger = logging.getLogger(__name__)


class CentralSyncService:
    """
    Coordonează sincronizarea centrală fără a bloca UI-ul.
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

        # Coalescing: source_key -> bool (True dacă un worker rulează)
        self._active_workers: Dict[str, bool] = {}
        # Coalescing: source_key -> bool (True dacă s-a cerut o resincronizare în timpul execuției)
        self._rerun_requested: Dict[str, bool] = {}

        self._active_threads: set[threading.Thread] = set()
        self._log_queue: queue.Queue[tuple[str, str]] = queue.Queue()
        self._closing = False
        # Garda de snapshot gol: source_key -> numărul de canale trimise anterior.
        self._last_channel_counts: Dict[str, int] = {}

        self._configure()

    def _configure(self) -> None:
        api_url = os.environ.get(self.ENV_API_URL, "").strip()
        token = os.environ.get(self.ENV_BEARER_TOKEN, "").strip()

        if not api_url or not token:
            self._enabled = False
            return

        registry = SourceRegistry()
        # policy_fn pentru fiecare sursă: intervalul implicit vine din setările monitorului.
        # Pentru Canale-TV: monitor_interval_min. Pentru TvTun: tvtun_interval_min.
        registry.register(
            CanaleTvNetAdapter(
                self._app.catalog,
                self._app.streams,
                policy_fn=lambda: policy_from_settings(self._app.settings),
            )
        )
        registry.register(
            TvtunAdapter(
                self._app.tvtun,
                policy_fn=lambda: policy_from_settings(
                    self._app.settings,
                    interval_min=self._app.settings.tvtun_interval_min,
                ),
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

    def mark_closing(self) -> None:
        """Oprește acceptarea de noi sincronizări și anulează resincronizările în așteptare."""
        with self._lock:
            self._closing = True
            # O cerere de resincronizare încă neconsumată nu mai trebuie executată niciodată.
            self._rerun_requested.clear()

    def drain_logs(self) -> list[tuple[str, str]]:
        """Preia mesajele din coadă (apelabil din thread-ul UI)."""
        msgs = []
        while True:
            try:
                msgs.append(self._log_queue.get_nowait())
            except queue.Empty:
                break
        return msgs

    def sync_source(self, source_key: str, started_at: Optional[datetime] = None, finished_at: Optional[datetime] = None) -> None:
        """
        Declanșează sincronizarea unei surse.
        Dacă un worker rulează deja, marchează necesitatea unei resincronizări la final.
        """
        with self._lock:
            if not self._enabled or self._closing:
                return

            if self._active_workers.get(source_key):
                self._rerun_requested[source_key] = True
                return

            thread = threading.Thread(
                target=self._worker_loop,
                args=(source_key, started_at, finished_at),
                name=f"sync-{source_key}",
                daemon=True,
            )
            self._active_workers[source_key] = True
            self._rerun_requested[source_key] = False
            # Pornirea și înregistrarea threadului se fac sub același lock cu rezervarea slotului:
            # nu există o fereastră în care slotul e ocupat, dar threadul nu e vizibil pentru
            # `_worker_alive()`. Workerul își ia lock-ul abia la finalul unei execuții, deci
            # nu se blochează aici.
            try:
                thread.start()
            except Exception as exc:  # noqa: BLE001
                # Fără acest rollback slotul ar rămâne ocupat pe vecie și toate cererile
                # următoare ar fi doar marcate pentru o resincronizare care nu va rula niciodată.
                self._active_workers[source_key] = False
                self._rerun_requested[source_key] = False
                self._log_queue.put(("ERROR", f"Nu pot porni sincronizarea {source_key}: {exc}"))
                return
            self._active_threads.add(thread)

    def _worker_loop(self, source_key: str, start: Optional[datetime], end: Optional[datetime]) -> None:
        """Execută sincronizarea și gestionează coalescing-ul."""
        try:
            while True:
                # Executăm sincronizarea
                self._run_one_sync(source_key, start, end)

                # Decizia de reluare sau eliberare a slotului trebuie să fie ATOMICĂ
                with self._lock:
                    if self._rerun_requested.get(source_key) and not self._closing:
                        self._rerun_requested[source_key] = False
                        # Resetăm timpii pentru a folosi starea curentă în resync
                        start, end = None, None
                        continue
                    else:
                        # Nicio cerere nouă sau închidere: eliberăm slotul în secțiunea critică
                        self._active_workers[source_key] = False
                        break
        finally:
            with self._lock:
                self._active_threads.discard(threading.current_thread())

    def _run_one_sync(self, source_key: str, started_at: Optional[datetime], finished_at: Optional[datetime]) -> None:
        """O singură execuție de payload + send."""
        try:
            if self._registry is None or self._client is None:
                return

            now = datetime.now(timezone.utc)
            s = started_at or now
            f = finished_at or now

            adapter = self._registry.get(source_key)
            payload = adapter.build_payload(s, f)

            # Garda de snapshot gol: nu trimite un payload cu 0 canale dacă store-ul local
            # are intrări (ar marca toate canalele existente ca missing în baza centrală).
            channel_count = len(payload.get("channels", []))
            if channel_count == 0 and (adapter.store_has_entries() or self._last_channel_counts.get(source_key, 0) > 0):
                self._log_queue.put((
                    "WARNING",
                    f"Snapshot gol pentru {source_key} (store local: {adapter.store_has_entries()}); "
                    f"sincronizarea a fost anulată pentru a nu marca toate canalele ca lipsă."
                ))
                return

            self._client.send_sync_payload(payload)
            self._last_channel_counts[source_key] = channel_count
            self._log_queue.put(("INFO", f"Sincronizare finalizată pentru {source_key}."))
        except Exception as exc:  # noqa: BLE001
            self._log_queue.put(("ERROR", f"Eroare sincronizare {source_key}: {exc}"))

    def _worker_alive(self) -> bool:
        """Verificare neblocantă a existenței thread-urilor active."""
        with self._lock:
            self._active_threads = {t for t in self._active_threads if t.is_alive()}
            return len(self._active_threads) > 0

    def wait_for_workers_nonblocking(self) -> bool:
        """
        Verificare neblocantă: toți workerii activi s-au terminat?
        """
        return not self._worker_alive()
