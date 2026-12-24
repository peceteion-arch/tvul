"""Polling coada „wanted" din catalogul central.

Serverul (WantedHandler) exponează GET /api/scanner/wanted: canalele pe care
cineva le-a cerut prin /iptv/<public_id>.m3u8 când streamul era expirat sau
lipsea. Scannerul le reîmprospătează (mecanismul existent al monitorului) și
trimite rezultatul prin POST /api/scanner/sync; SyncProcessor curăță apoi
marcajul needs_refresh.

Acest modul:
- Polling ~30 s (env `TVTESTER_CENTRAL_WANTED_SECONDS`, implicit 30, 0 = off).
- Caută în catalogul local fiecare (source, source_channel_key) și forțează
  reîmprospătarea PRIORITARĂ (nu duplică logica de captură Chrome):
    * Canale-tv.net: `StreamRecord.refresh_due = now` (prima încercare: imediat).
    * TvTun:         `TvTunEntry.refresh_due = now` (echivalentul TvTun).
- Chei necunoscute → log debug (ignoră, nu trimite nimic).
- Erori de rețea → backoff, fără spam în log.
- Thread-safe: rulează în propriul său thread daemon; nu blochează Tkinter.

Nu forțează reîmprospătarea pe canale cu `enabled=False` sau `recheck_min=-1`
(oprit) — acestea rămân oprite; `wanted` le forțează doar pe cele active.
"""

from __future__ import annotations

import logging
import queue
import threading
from typing import Callable, Optional

import httpx
from tvtester import __version__ as SCANNER_VERSION
from tvtester.util import now_iso

from central_sync.client import CentralSyncClient, HTTPError, get_user_agent

logger = logging.getLogger(__name__)


WANTED_ENV_SECONDS = "TVTESTER_CENTRAL_WANTED_SECONDS"
DEFAULT_WANTED_INTERVAL_S = 30.0
# Limita de backoff maxim la eroare (ca să nu spâmăm log-ul).
MAX_BACKOFF_S = 120.0
# La 4xx (ex. token greșit) eroarea nu dispare singură: așteptăm mai mult între încercări.
CLIENT_ERROR_WAIT_S = 120.0

# Semnătura callback-ului de aplicare: (source, source_channel_key, now_iso) -> bool.
# True = canal cunoscut și activ, s-a forțat reîmprospătarea; False = necunoscut / oprit.
ApplyWanted = Callable[[str, str, str], bool]


class WantedPoller:
    """Pornește / oprește bucla de polling a cozei de «wanted».

    Folosit de `CentralSyncService`. Nu are dependințe de UI: primește un `client`
    (`CentralSyncClient`) și un callback `apply_wanted(source, key, now) -> bool`
    prin care forțează reîmprospătarea în starea locală.
    """

    def __init__(
        self,
        client: CentralSyncClient,
        apply_wanted: ApplyWanted,
        interval_s: float = DEFAULT_WANTED_INTERVAL_S,
    ) -> None:
        if interval_s <= 0:
            raise ValueError("interval_s must be > 0 (to disable, don't start the poller)")
        self._client = client
        self._apply_wanted = apply_wanted
        self._interval_s = interval_s

        self._thread: Optional[threading.Thread] = None
        self._thread_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._current_backoff_s = 0.0
        # Ultimul cod 4xx deja raportat: aceeași eroare nu se mai loghează la fiecare rundă.
        self._last_client_error: Optional[int] = None
        self._log_queue: "queue.Queue[tuple[str, str]]" = queue.Queue()

    # --------------------------------------------------------
    # start / stop
    # --------------------------------------------------------

    def start(self) -> None:
        """Pornește bucla (idempotent). Fără efect dacă e deja pornită."""
        with self._thread_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            t = threading.Thread(
                target=self._loop,
                name="central-wanted-poller",
                daemon=True,
            )
            self._thread = t
            try:
                t.start()
            except Exception as exc:  # noqa: BLE001
                self._thread = None
                self._log_queue.put(("ERROR", f"Nu pot porni polling-ul wanted: {exc}"))

    def stop(self) -> None:
        """Opriște bucla (nu așteaptă thread-ul; e daemon)."""
        with self._thread_lock:
            self._stop_event.set()
            self._thread = None

    @property
    def running(self) -> bool:
        with self._thread_lock:
            return self._thread is not None and self._thread.is_alive()

    # --------------------------------------------------------
    # bucla
    # --------------------------------------------------------

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self._poll_once()
            except Exception as exc:  # noqa: BLE001
                # Orice eroare (bug) se loghează, nu crash.
                self._log_queue.put(("ERROR", f"Wanted: {exc}"))

            # Așteptăm intervalul de polling; dacă am backoff, îl folosim.
            wait_s = self._current_backoff_s if self._current_backoff_s > 0 else self._interval_s
            self._stop_event.wait(wait_s)

    def _poll_once(self) -> None:
        """O singură rundă de polling pentru toată coada de «wanted» (fără filtru pe sursă)."""
        try:
            data = self._fetch_wanted()
        except HTTPError as exc:
            if exc.status_code < 500:
                # 4xx (ex. 401 token greșit): nu se repară singură. Se loghează o singură dată
                # per cod de eroare, iar între încercări se așteaptă mai mult.
                if self._last_client_error != exc.status_code:
                    self._last_client_error = exc.status_code
                    self._log_queue.put((
                        "WARNING",
                        f"Wanted: HTTP {exc.status_code} (cerere respinsă de server; verifică "
                        f"tokenul/adresa). Reîncerc la {CLIENT_ERROR_WAIT_S:.0f}s, fără alte mesaje.",
                    ))
                self._current_backoff_s = CLIENT_ERROR_WAIT_S
                return
            # 5xx: backoff exponențial (valoarea se calculează O SINGURĂ dată).
            previous = self._current_backoff_s
            current = self._next_backoff()
            self._log_queue.put((
                "WARNING",
                f"Wanted: HTTP {exc.status_code}; backoff {previous:.0f}s → {current:.0f}s.",
            ))
            return
        except (TimeoutError, ConnectionError) as exc:
            previous = self._current_backoff_s
            current = self._next_backoff()
            self._log_queue.put((
                "WARNING",
                f"Wanted: {type(exc).__name__}; backoff {previous:.0f}s → {current:.0f}s.",
            ))
            return

        # Răspuns valid: orice eroare anterioară s-a rezolvat.
        self._last_client_error = None
        channels = data.get("channels") or []
        if not channels:
            self._current_backoff_s = 0.0
            return

        now_stamp = now_iso()
        applied = 0
        for channel in channels:
            if not isinstance(channel, dict):
                continue
            source = channel.get("source")
            source_channel_key = channel.get("source_channel_key")
            if not source or not source_channel_key:
                logger.debug("Wanted: canal fără source/key, ignorat: %s", channel)
                continue

            # APLICĂ forțarea de reîmprospătare în starea locală.
            # `apply_wanted` întoarce True dacă a reușit (canalul e cunoscut activ),
            # False dacă e necunoscut / oprit (log debug în implementarea sa).
            try:
                ok = self._apply_wanted(source, source_channel_key, now_stamp)
            except Exception as exc:  # noqa: BLE001
                self._log_queue.put((
                    "WARNING",
                    f"Wanted: eroare la aplicarea {source}/{source_channel_key}: {exc}",
                ))
                continue
            if ok:
                applied += 1

        self._current_backoff_s = 0.0  # resetăm backoff-ul la succes
        if applied:
            self._log_queue.put((
                "INFO",
                f"Wanted: {applied} canal(e) marcate pentru reîmprospătare prioritară.",
            ))

    def _fetch_wanted(self) -> dict:
        """GET /api/scanner/wanted (fără filtru pe sursă: toată coada)."""
        from urllib.parse import urljoin
        url = urljoin(self._client.config.api_url, self._client.WANTED_ENDPOINT)
        headers = {
            "Authorization": f"Bearer {self._client.config.bearer_token}",
            "User-Agent": get_user_agent(SCANNER_VERSION),
        }
        try:
            with httpx.Client(timeout=15.0, verify=True) as http:
                response = http.get(url, headers=headers)
        except httpx.TimeoutException as e:
            raise TimeoutError("wanted polling timed out") from e
        except httpx.ConnectError as e:
            raise ConnectionError("failed to connect for wanted polling") from e
        try:
            response.raise_for_status()
            data = response.json()
            if not isinstance(data, dict):
                raise ValueError("wanted response is not a JSON object")
            return data
        except httpx.HTTPStatusError as e:
            raise HTTPError(
                status_code=e.response.status_code,
                message=f"Server returned HTTP {e.response.status_code}"
            ) from e

    def _next_backoff(self) -> float:
        """Crește backoff-ul exponențial (plafonat la MAX_BACKOFF_S), îl reține și îl întoarce.

        Se apelează O SINGURĂ dată per eroare: are efect secundar.
        """
        self._current_backoff_s = min(
            MAX_BACKOFF_S,
            (self._current_backoff_s or 1.0) * 2.0,
        )
        return self._current_backoff_s

    # --------------------------------------------------------
    # loguri (apelabile din UI)
    # --------------------------------------------------------

    def drain_logs(self) -> list[tuple[str, str]]:
        msgs: list[tuple[str, str]] = []
        while True:
            try:
                msgs.append(self._log_queue.get_nowait())
            except queue.Empty:
                break
        return msgs
