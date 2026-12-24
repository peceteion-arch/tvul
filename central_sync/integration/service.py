"""
Serviciu de integrare pentru sincronizarea centrală.

Implementează coalescing-ul cererilor (cel mult o resincronizare planificată
în timpul execuției) și thread-safety pentru logging.
"""

from __future__ import annotations

import logging
import os
import random
import threading
import time
import queue
from datetime import datetime, timezone
from typing import Any, Optional, Dict

from central_sync.client import CentralSyncClient, SyncConfig, HTTPError
from central_sync.integration.wanted import WantedPoller
from central_sync.orchestrator import CentralSyncOrchestrator
from central_sync.sources.registry import SourceRegistry
from central_sync.sources.canale_tv_net import CanaleTvNetAdapter
from central_sync.sources.tvtun import TvtunAdapter
from tvtester.catalog.monitor import policy_from_settings
from tvtester.catalog.entries import RECHECK_OFF
from tvtester.catalog.tvtun_store import MODE_LIVE

logger = logging.getLogger(__name__)


class CentralSyncService:
    """
    Coordonează sincronizarea centrală fără a bloca UI-ul.
    """

    ENV_API_URL = "TVTESTER_CENTRAL_API_URL"
    ENV_BEARER_TOKEN = "TVTESTER_CENTRAL_BEARER_TOKEN"
    ENV_WANTED_SECONDS = "TVTESTER_CENTRAL_WANTED_SECONDS"

    # Interval minim între două sincronizări ale aceleiași surse (rate-limiting triggere).
    MIN_SYNC_INTERVAL_S: float = 60.0
    # Sync periodic de siguranță: retrimite snapshotul complet la fiecare ~10 min.
    PERIODIC_SYNC_INTERVAL_S: float = 600.0
    # Retry pentru erori de rețea / 5xx: încercări maxime, delay bază (sec), multiplicator exponențial.
    MAX_ATTEMPTS: int = 3
    RETRY_BASE_DELAY_S: float = 1.0
    RETRY_MULTIPLIER: float = 2.0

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
        # Rate-limiting: source_key -> momentul (time.monotonic) la care s-a terminat ultima
        # sincronizare. Un trigger nou înaintea MIN_SYNC_INTERVAL_S se ignoră.
        self._last_sync_completed_at: Dict[str, float] = {}
        # Trailing-edge: un trigger venit prea devreme NU se pierde, ci se amână până la
        # sfârșitul ferestrei. source_key -> Timer în așteptare (cel mult unul per sursă).
        self._deferred_timers: Dict[str, threading.Timer] = {}
        # Sync periodic de siguranță.
        self._periodic_thread: Optional[threading.Thread] = None
        self._periodic_stop: Optional[threading.Event] = None
        # Polling coada de «wanted».
        self._wanted_poller: Optional[WantedPoller] = None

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

        try:
            client = CentralSyncClient(SyncConfig(api_url=api_url, bearer_token=token))
        except ValueError as exc:
            # URL invalid (ex: http:// pe host ne-local) → serviciul rămâne dezactivat,
            # se loghează clar, fără crash.
            self._log_queue.put(("ERROR", f"Configurație central_sync invalidă: {exc}"))
            return

        orchestrator = CentralSyncOrchestrator(registry, client)

        self._registry = registry
        self._client = client
        self._orchestrator = orchestrator
        self._enabled = True

        # Polling coada de «wanted»: e opțional, pornit la crearea serviciului dacă e
        # activat prin env. Fără acest modul, comportamentul rămâne identic cu cel existent.
        wanted_seconds = os.environ.get(self.ENV_WANTED_SECONDS, "").strip()
        self._wanted_seconds = self._parse_wanted_seconds(wanted_seconds)
        if self._wanted_seconds > 0:
            self._wanted_poller = WantedPoller(
                client=client,
                apply_wanted=self._apply_wanted_channel,
                interval_s=self._wanted_seconds,
            )
            self._wanted_poller.start()

    @staticmethod
    def _parse_wanted_seconds(raw: str) -> float:
        """Interpretează `TVTESTER_CENTRAL_WANTED_SECONDS`: implicit 30, 0 = off, <0 = invalid."""
        from central_sync.integration.wanted import DEFAULT_WANTED_INTERVAL_S
        if not raw:
            return DEFAULT_WANTED_INTERVAL_S
        try:
            value = float(raw)
        except ValueError:
            return 0.0  # valoare invalidă → dezactivat, fără crash.
        return max(0.0, value)

    @property
    def enabled(self) -> bool:
        return self._enabled

    def start_wanted_polling(self) -> None:
        """Pornește polling-ul cozei de «wanted» (dacă e activat prin env)."""
        if self._wanted_poller is not None:
            self._wanted_poller.start()

    def stop_wanted_polling(self) -> None:
        """Opresc polling-ul «wanted» (apelabil la închidere, fără să blocheze UI)."""
        if self._wanted_poller is not None:
            self._wanted_poller.stop()

    # --------------------------------------------------------
    # «Wanted» → forțarea prioritizării unei reîmprospetări
    # --------------------------------------------------------

    def _apply_wanted_channel(self, source: str, source_channel_key: str, now_iso: str) -> bool:
        """Forțează reîmprospătarea PRIORITARĂ pentru un canal din coada de «wanted».

        Folosește mecanismul EXISTENT al monitorului (refresh_due = acum) — NU duplică
        logica de captură Chrome. Întoarce True dacă canalul e cunoscut și activ; False
        dacă e necunoscut, oprit (enabled=False) sau excludere de monitorizare (recheck_min=-1).
        """
        if source == "canale_tv_net":
            entry = self._app.catalog.get(source_channel_key)
            if entry is None:
                return False
            record = self._app.streams.get(source_channel_key)
            if record is None:
                return False
            # Canale oprite / excluse din monitorizare nu se reîmprospătează.
            if not entry.enabled or entry.recheck_min == RECHECK_OFF:
                return False
            # Cerem o VERIFICARE imediată (HTTP, ieftină), nu o captură Chrome: dacă streamul
            # e într-adevăr mort, monitorul escaladează singur la reîmprospătare (refresh_due),
            # cu ritmul și limitele lui. A seta direct `refresh_due` ar sări peste verificare
            # și ar forța o captură completă chiar și pentru un stream sănătos.
            # O înregistrare cu `refresh_due` deja setat e deja în curs de reîmprospătare.
            if not record.refresh_due:
                record.next_check = now_iso
            return True

        if source == "tvtun":
            tvtun_store = getattr(self._app, "tvtun", None)
            if tvtun_store is None:
                return False
            entry = tvtun_store.get(source_channel_key)
            if entry is None:
                return False
            # Doar LIVE se servește; VOD rămâne exclus din coada de «wanted».
            if entry.mode != MODE_LIVE or not entry.enabled or entry.recheck_min == RECHECK_OFF:
                return False
            # La fel ca la Canale-TV: verificare imediată; escaladarea la scanare o face monitorul.
            if not entry.refresh_due:
                entry.next_check = now_iso
            return True

        # Sursă necunoscută → ignorăm (log debug în poller).
        return False

    def mark_closing(self) -> None:
        """Oprește acceptarea de noi sincronizări și anulează resincronizările în așteptare."""
        with self._lock:
            self._closing = True
            # O cerere de resincronizare încă neconsumată nu mai trebuie executată niciodată.
            self._rerun_requested.clear()
            for timer in self._deferred_timers.values():
                timer.cancel()
            self._deferred_timers.clear()
            self._stop_periodic_locked()
        # Opresc polling-ul «wanted» (fără să țin lock-ul: e un thread independent).
        self.stop_wanted_polling()

    def drain_logs(self) -> list[tuple[str, str]]:
        """Preia mesajele din coadă (apelabil din thread-ul UI).

        Include log-urile serviciului și ale polling-ului «wanted» (dacă rulează).
        """
        msgs = []
        while True:
            try:
                msgs.append(self._log_queue.get_nowait())
            except queue.Empty:
                break
        if self._wanted_poller is not None:
            msgs.extend(self._wanted_poller.drain_logs())
        return msgs

    # --------------------------------------------------------
    # Sync periodic de siguranță
    # --------------------------------------------------------

    def start_periodic_sync(self) -> None:
        """Pornește timerul de siguranță (~10 min). Fără efect dacă serviciul e dezactivat.

        Pornește un thread daemon care, la fiecare `PERIODIC_SYNC_INTERVAL_S`, trimitе
        snapshotul complet pentru fiecare sursă înregistrată. Fără să blocheze UI-ul:
        totul se desfășoară în thread-uri separate, iar `sync_source` e neblocant.
        """
        with self._lock:
            if not self._enabled:
                return
            if self._periodic_thread is not None and self._periodic_thread.is_alive():
                return
            self._periodic_stop = threading.Event()
            stop_event = self._periodic_stop
            thread = threading.Thread(
                target=self._periodic_loop,
                args=(stop_event,),
                name="central-sync-periodic",
                daemon=True,
            )
            self._periodic_thread = thread
            try:
                thread.start()
            except Exception as exc:  # noqa: BLE001
                self._periodic_thread = None
                self._periodic_stop = None
                self._log_queue.put(("ERROR", f"Nu pot porni sync-ul periodic: {exc}"))

    def _periodic_loop(self, stop_event: threading.Event) -> None:
        """Bucla de siguranță: la fiecare interval, sincronizează toate sursele."""
        # Așteptăm intervalul ÎNAINTE de prima trimitere, ca la pornire să nu
        # suprimem sincronizarea imediată a unui trigger.
        while not stop_event.wait(self.PERIODIC_SYNC_INTERVAL_S):
            if self._closing or stop_event.is_set():
                break
            if self._registry is None:
                continue
            for adapter in self._registry.list_adapters():
                self.sync_source(adapter.source_key)

    def stop_periodic_sync(self) -> None:
        """Oprește timerul periodic (apelabil din UI, fără să blocheze)."""
        with self._lock:
            self._stop_periodic_locked()

    def _stop_periodic_locked(self) -> None:
        """Oprește timerul periodic (cu `_lock` deja deținut)."""
        if self._periodic_stop is not None:
            self._periodic_stop.set()
        self._periodic_thread = None
        self._periodic_stop = None

    def sync_source(
        self,
        source_key: str,
        started_at: Optional[datetime] = None,
        finished_at: Optional[datetime] = None,
        force: bool = False,
    ) -> None:
        """
        Declanșează sincronizarea unei surse.

        - Dacă un worker rulează deja, marchează necesitatea unei resincronizări la final.
        - Dacă ultima sincronizare s-a terminat acum < MIN_SYNC_INTERVAL_S, triggerul NU se
          pierde: se programează o singură sincronizare la sfârșitul ferestrei (trailing-edge).
          Starea locală se citește în momentul rulării, deci câte triggere vin între timp
          se contopesc într-o singură trimitere, cu datele cele mai noi.
        - `force=True` ignoră fereastra (folosit doar de timerul de amânare).
        """
        with self._lock:
            if not self._enabled or self._closing:
                return

            if self._active_workers.get(source_key):
                self._rerun_requested[source_key] = True
                return

            # Interval minim între două sincronizări ale aceleiași surse: dacă ultima s-a
            # terminat acum < MIN_SYNC_INTERVAL_S, ignorăm triggerul. Coalescing-ul de mai sus
            # acoperă deja cazul în care un worker rulează; aceasta e o a doua gardă pentru
            # triggerii frecvenți (monitorul) care s-ar else supraîncărca serverul.
            if not force:
                last_completed = self._last_sync_completed_at.get(source_key)
                if last_completed is not None:
                    remaining = self.MIN_SYNC_INTERVAL_S - (time.monotonic() - last_completed)
                    if remaining > 0:
                        self._defer_locked(source_key, remaining)
                        return

            # Pornim acum: o amânare în așteptare ar deveni redundantă.
            pending = self._deferred_timers.pop(source_key, None)
            if pending is not None:
                pending.cancel()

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

    def _defer_locked(self, source_key: str, remaining: float) -> None:
        """Programează sincronizarea amânată (cu `_lock` deținut). Cel mult un timer per sursă."""
        if source_key in self._deferred_timers:
            return
        # Mică marjă peste fereastră, ca la declanșare `remaining` să fie sigur <= 0.
        timer = threading.Timer(remaining + 0.05, self._deferred_fire, args=(source_key,))
        timer.daemon = True
        self._deferred_timers[source_key] = timer
        try:
            timer.start()
        except Exception as exc:  # noqa: BLE001
            self._deferred_timers.pop(source_key, None)
            self._log_queue.put(("ERROR", f"Nu pot programa sincronizarea amânată {source_key}: {exc}"))

    def _deferred_fire(self, source_key: str) -> None:
        """Apelat de timer: rulează sincronizarea amânată (dacă aplicația nu se închide)."""
        with self._lock:
            self._deferred_timers.pop(source_key, None)
            if self._closing:
                return
        self.sync_source(source_key, force=True)

    def _worker_loop(self, source_key: str, start: Optional[datetime], end: Optional[datetime]) -> None:
        """Execută sincronizarea și gestionează coalescing-ul."""
        try:
            while True:
                # Executăm sincronizarea
                self._run_one_sync(source_key, start, end)

                # Înregistrăm momentul final pentru rate-limiting (chiar și la eroare, ca să nu
                # lovim serverul în rafală). Deoarece trebuie să fie atomic cu decizia de mai jos,
                # ambele operații se fac într-o singură secțiune critică.
                with self._lock:
                    self._last_sync_completed_at[source_key] = time.monotonic()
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
        """O singură execuție de payload + send, cu retry pe erori tranzitorii (timeout/conectare/5xx).

        - `TimeoutError` / `ConnectionError` / HTTP 5xx → până la `MAX_ATTEMPTS` încercări,
          cu backoff exponențial + jitter (fără a bloca UI-ul: e un worker în fundal).
        - HTTP 4xx → NU se reîncearcă (eroare permanentă); se loghează clar, fără corpul răspunsului.
        - Fără coadă persistentă: dacă toate încercările eșuează, payload-ul se reconstruiește
          din starea locală la următorul trigger (monitor / periodic).
        """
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

        last_exc: Exception | None = None
        for attempt in range(self.MAX_ATTEMPTS):
            try:
                self._client.send_sync_payload(payload)
            except HTTPError as exc:
                if exc.status_code < 500:
                    # 4xx: eroare permanentă, nu are rost să reîncercăm.
                    self._log_queue.put((
                        "ERROR",
                        f"Sincronizare {source_key}: HTTP {exc.status_code} (cerinție respinsă de server), "
                        f"fără retry.",
                    ))
                    return
                # 5xx: eroare tranzitorie, reîncercăm mai jos.
                last_exc = exc
            except (TimeoutError, ConnectionError) as exc:
                last_exc = exc
            except Exception as exc:  # noqa: BLE001
                # Erori neașteptate (bug, eroare de rețea nedefinită, etc.) se loghează
                # fără retry; la următorul trigger se reconstruiește payloadul.
                self._log_queue.put((
                    "ERROR",
                    f"Eroare sincronizare {source_key}: {exc}",
                ))
                return
            else:
                # Succes.
                self._last_channel_counts[source_key] = channel_count
                self._log_queue.put(("INFO", f"Sincronizare finalizată pentru {source_key}."))
                return

            # Retry cu backoff exponențial + jitter.
            if attempt < self.MAX_ATTEMPTS - 1:
                delay = self.RETRY_BASE_DELAY_S * (self.RETRY_MULTIPLIER ** attempt)
                delay *= random.uniform(0.5, 1.5)
                self._log_queue.put((
                    "WARNING",
                    f"Sincronizare {source_key}: încercare {attempt + 1}/{self.MAX_ATTEMPTS} eșuată "
                    f"({type(last_exc).__name__ if last_exc else 'unknown'}); reîncerc peste {delay:.1f}s.",
                ))
                time.sleep(delay)
                continue
            else:
                self._log_queue.put((
                    "ERROR",
                    f"Sincronizare {source_key}: toate cele {self.MAX_ATTEMPTS} încercări au eșuat "
                    f"({type(last_exc).__name__ if last_exc else 'unknown'}); se va reîncerca la următorul trigger.",
                ))
                return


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
