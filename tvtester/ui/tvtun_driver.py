"""Pilotul scanărilor TvTun: scanări programate (cu pauza orară) + scanări manuale.

La fiecare ~3 secunde (în thread-ul UI):
  1. strânge scanările terminate (rezultat -> salvare în tvtun.json);
  2. pornește, la nevoie, o scanare MANUALĂ din coadă (ignoră pauza orară și comutatorul automat);
  3. dacă scanarea automată e pornită și nu e pauză orară: verificări HTTP pentru canalele LIVE
     datorate și O singură scanare programată, cât permite planificatorul.

Reutilizează `Monitor` (reîncercări, pauze, anti-bot), cu buget SEPARAT de canale-tv:
fiecare site are propriul ritm și propriul disjunctor. Mereu un singur tab odată.
"""

from __future__ import annotations

import asyncio
import queue
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING

from dataclasses import dataclass

from ..catalog.entries import ST_DEAD, ST_ERROR, ST_OK, ST_UNKNOWN
from ..catalog.monitor import Monitor, format_wait, policy_from_settings, seconds_until, _iso
from ..catalog.tvtun_store import MODE_LIVE, MODE_VOD, TvTunEntry
from ..models import Kind
from ..recheck import CheckResult, check_stream
from ..util import is_http_url
from .monitor_driver import CaptureSlot


@dataclass(frozen=True)
class VodCheckResult:
    """Rezultatul verificării HTTP pentru un VOD rezolvat individual (FAZA 3D).

    Păstrează separarea dintre rezoluția Chrome și verificarea HTTP:
    - Nu modifica starea persistentă a canalului / itemului.
    - Numai expune rezultatul verificării pentru consumul ulterior.
    """
    entry_key: str
    prog_id: str
    stream_url: str
    referer: str
    success: bool   # True dacă rezoluția Chrome a avut succes
    status: str     # ST_OK, ST_DEAD, ST_BLOCKED, ST_ERROR etc. din check_stream
    detail: str     # Detaliul verificării HTTP
    reason: str     # Motivul eșecului rezoluției (dacă rezoluția a eșuat)


@dataclass(frozen=True)
class VodResolveResult:
    """Rezultatul unei rezoluții individuale VOD, transmis intern către un consumator."""
    entry_key: str
    prog_id: str
    title: str = ""
    stream_url: str = ""
    referer: str = ""
    success: bool = False
    reason: str = ""

if TYPE_CHECKING:
    from .tabs.tvtun import TvTunTab

TICK_MS = 3000
SAVE_EVERY_S = 20.0
MAX_CHECKS_PER_TICK = 25
MANUAL_STAGGER_S = (4.0, 10.0)   # pauză aleatorie între scanările manuale (anti-bot)
BASE_TIMEOUT_S = 60.0
PER_RESOLVE_S = 12.0
MAX_TIMEOUT_S = 300.0


class ScanSlot(CaptureSlot):
    """O scanare în curs (un tab deschis)."""

    def __init__(self, future, started: float, manual: bool, timeout: float,
                 individual: bool = False, prog_id: str = "") -> None:
        super().__init__(future, started)
        self.manual = manual
        self.timeout = timeout
        self.individual = individual   # True = rezoluție individuală VOD (nu scanare de listă)
        self.prog_id = prog_id        # programul țintit (doar pentru individual)


class TvTunDriver:
    def __init__(self, tab: "TvTunTab") -> None:
        self.tab = tab
        self.app = tab.app
        self.store = tab.app.tvtun
        self.monitor = Monitor(
            lambda: policy_from_settings(self.app.settings, interval_min=self.app.settings.tvtun_interval_min),
            quiet_fn=self.app.quiet_hours,
        )
        self.slots: dict[str, ScanSlot] = {}
        self.checking: set[str | tuple[str, str]] = set()
        self.manual_queue: list[tuple[str, tuple[str, ...]]] = []
        self.dirty = False
        self._results: "queue.Queue[tuple[str, str | None, CheckResult]]" = queue.Queue()
        self._resolve_results: "queue.Queue[VodResolveResult]" = queue.Queue()
        self._vod_check_results: "queue.Queue[VodCheckResult]" = queue.Queue()
        self._shared_executor: ThreadPoolExecutor | None = None
        self._executor_lock = threading.Lock()
        self._driver_active = True
        self._next_manual_start = 0.0
        self._after_id = None
        self._last_save = time.monotonic()
        self._announced_pause = 0.0
        self._net_warned = False

    # ---------- executorul partajat al verificărilor HTTP ----------
    #
    # TOATE verificările (LIVE, VOD periodic, VOD rezolvat) trec EXCLUSIV prin `_submit_shared_check`,
    # deci `recheck_workers` e o limită globală. Starea ciclului de viață (`_driver_active`,
    # `_shared_executor`) se modifică doar sub `_executor_lock`. Lock-ul NU e reentrant, intenționat:
    # `_get_shared_executor()` îl ia singur, `_get_shared_executor_locked()` îl presupune deținut.

    def _get_shared_executor(self) -> ThreadPoolExecutor:
        """Executorul partajat, creat lazy și thread-safe (o singură instanță)."""
        with self._executor_lock:
            return self._get_shared_executor_locked()

    def _get_shared_executor_locked(self) -> ThreadPoolExecutor:
        """Doar cu `_executor_lock` deja deținut."""
        if self._shared_executor is None:
            workers = max(1, int(self.app.settings.recheck_workers))
            self._shared_executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="tvtun-check")
        return self._shared_executor

    def _submit_shared_check(self, task_id: str, func, *args) -> bool:
        """Trimite `func(*args)` în executorul partajat, atomic față de `stop()`.

        True = acceptat. False = respins (driver oprit sau submit eșuat): apelantul își scoate singur
        `task_id` din `checking`, fără să publice vreun rezultat pentru o verificare care nu a pornit.
        Lock-ul se ține doar cât durează submit-ul, niciodată cât rulează task-ul.
        """
        failure: Exception | None = None
        with self._executor_lock:
            if not self._driver_active:
                return False
            try:
                future = self._get_shared_executor_locked().submit(func, *args)
            except Exception as exc:  # noqa: BLE001 - RuntimeError (închis) sau «can't start new thread»
                failure = exc
        if failure is not None:
            self.app.log_line(Kind.WARNING, f"TvTun: nu pot porni verificarea {task_id}: {failure}")
            return False

        def _release_if_cancelled(done) -> None:
            # un task anulat la stop() nu va rula niciodată, deci nu-și va elibera singur id-ul
            if done.cancelled():
                self.checking.discard(task_id)

        future.add_done_callback(_release_if_cancelled)
        return True

    @property
    def enabled(self) -> bool:
        return bool(self.app.settings.tvtun_monitor_enabled)

    def start(self) -> None:
        """Bucla rulează mereu (scanările manuale au nevoie de ea); partea programată depinde de `enabled`."""
        with self._executor_lock:
            self._driver_active = True
        if self._after_id is None:
            self._after_id = self.app.root.after(1500, self._tick)

    def stop(self) -> None:
        # Starea ciclului de viață se schimbă atomic, sub același lock ca submit-ul: după acest bloc
        # niciun submit nu mai poate ajunge la executorul vechi, iar unul nou nu se mai creează.
        with self._executor_lock:
            self._driver_active = False
            executor, self._shared_executor = self._shared_executor, None
        if self._after_id is not None:
            self.app.root.after_cancel(self._after_id)
            self._after_id = None
        self.cancel_all()
        if executor is not None:
            # Verificările încă în coadă se anulează (altfel procesul rămâne agățat la ieșire cât timp
            # se golește coada); cele deja pornite se termină singure, au timeout.
            executor.shutdown(wait=False, cancel_futures=True)
        self.flush(force=True)

    def set_enabled(self, on: bool) -> None:
        self.app.settings.tvtun_monitor_enabled = on
        self.app.save_settings()
        if on:
            self.app.log_line(
                Kind.INFO,
                f"Scanare automată TvTun pornită: la {self.app.settings.tvtun_interval_min} min "
                "(per canal se poate schimba din «Opțiuni…»).",
            )
        else:
            self.cancel_scheduled()
            self.app.log_line(Kind.INFO, "Scanare automată TvTun oprită (cele manuale rămân posibile).")
        self.tab.refresh_all_rows()

    def cancel_scheduled(self) -> None:
        """Anulează doar capturile programate obișnuite (manual=False, individual=False).
        Rezoluțiile individuale nu sunt capturi programate — nu le anulează și nu
        apasă `Monitor.abort_capture()` pentru ele."""
        for key, slot in list(self.slots.items()):
            if slot.manual or slot.individual:
                continue
            slot.future.cancel()
            self.monitor.abort_capture(key, self.store.get(key))
            del self.slots[key]
            self.dirty = True

    def forget(self, key: str) -> None:
        """Canalul a fost șters: scoate-l din coadă și oprește scanarea lui (tabul se închide)."""
        self.manual_queue = [(k, ids) for k, ids in self.manual_queue if k != key]
        slot = self.slots.pop(key, None)
        if slot is not None:
            slot.future.cancel()
            # doar capturile programate obișnuite apasă Monitor.abort_capture
            if not slot.individual and not slot.manual:
                self.monitor.abort_capture(key)
        self.checking.discard(key)

    def cancel_all(self) -> None:
        """Oprește tot ce rulează (tab-urile se închid) și golește coada manuală.
        Rezoluțiile individuale sunt anulate FĂRĂ `Monitor.abort_capture()`."""
        self.manual_queue.clear()
        for key, slot in list(self.slots.items()):
            slot.future.cancel()
            # doar capturile programate obișnuite apasă Monitor
            if not slot.manual and not slot.individual:
                self.monitor.abort_capture(key, self.store.get(key))
            self.dirty = True
        self.slots.clear()

    # --------------------------------------------------------
    # scanări manuale
    # --------------------------------------------------------

    def scan_now(self, keys: list[str], resolve_ids: tuple[str, ...] = ()) -> int:
        """Pune canalele în coada manuală (câte unul odată). Întoarce câte s-au adăugat."""
        queued = {key for key, _ids in self.manual_queue}
        added = 0
        for key in keys:
            if self.store.get(key) is not None and key not in queued and key not in self.slots:
                self.manual_queue.append((key, tuple(resolve_ids)))
                queued.add(key)
                added += 1
        if added:
            self.tab.refresh_all_rows()
        return added

    # --------------------------------------------------------
    # bucla
    # --------------------------------------------------------

    def _tick(self) -> None:
        self._after_id = None
        try:
            self._harvest()
            self._drain_resolve_results()
            self._drain_checks()
            self._start_manual()
            if self.enabled:
                self._schedule_checks()
                self._schedule_scans()
            self.flush()
            self.tab.refresh_all_rows()
        except Exception as exc:  # noqa: BLE001 - o eroare într-un tick nu are voie să oprească bucla
            self.app.log_line(Kind.ERROR, f"TvTun: {exc}")
        finally:
            if self._after_id is None:
                self._after_id = self.app.root.after(TICK_MS, self._tick)

    def _drain_resolve_results(self) -> None:
        """Consumează rezultatele rezoluției individuale și lansează verificările HTTP pentru cele valide.

        Un singur consumator (acest ciclu) evită concurența și procesarea duplicată.
        Rezultatele eșuate nu pornesc verificări HTTP.
        """
        results = self.get_resolve_results()
        for result in results:
            if not result.success:
                continue
            self._spawn_vod_check_from_resolve(result)

    def flush(self, force: bool = False) -> None:
        if self.dirty and (force or time.monotonic() - self._last_save >= SAVE_EVERY_S):
            self._persist()

    def _persist(self) -> None:
        try:
            self.store.save()
        except OSError as exc:
            self.app.log_line(Kind.ERROR, f"Nu pot salva canalele TvTun: {exc}")
        self.dirty = False
        self._last_save = time.monotonic()

    # ---------- pornirea unei scanări ----------

    def _launch(self, entry: TvTunEntry, manual: bool, resolve_ids: tuple[str, ...] = ()) -> bool:
        wanted = len(set(resolve_ids)) + entry.resolve_first
        timeout = min(MAX_TIMEOUT_S, BASE_TIMEOUT_S + PER_RESOLVE_S * wanted)
        future = self.app.safe(
            self.app.browser.scan_tvtun_tab, entry.url, timeout, tuple(resolve_ids), entry.resolve_first
        )
        if future is None:
            return False

        if not manual:
            self.monitor.mark_capture_started(entry.key, entry)
        self.slots[entry.key] = ScanSlot(future, time.monotonic(), manual, timeout)
        self.dirty = True
        label = "scanare manuală" if manual else f"scanare {entry.attempts}/{self.monitor.policy.max_attempts}"
        self.app.log_line(Kind.INFO, f"{entry.display_name}: {label}...")
        self.tab.refresh_row(entry.key)
        return True

    def _resolve_single_vod(self, entry: TvTunEntry, prog_id: str) -> bool:
        """Lansează o rezoluție Chrome țintită pentru un singul program VOD.

        Solicită browserului `scan_tvtun_tab(entry.url, timeout, (prog_id,), entry.resolve_first)`.
        Rezultul ajunge prin `self.slots` -> `_harvest()`, de unde se poate asocia cu `entry.key`
        și `prog_id`. Nu modifică starea persistentă a itemului (faza următoare).

        Păstrează mecanismul «un singur tab odată»: returnează False dacă există deja o captură
        Chrome activă (`self.slots` nevid) sau dacă browserul nu răspunde.
        """
        if not prog_id or not prog_id.strip():
            return False
        if self.slots or self.app.browser_state != "ready":
            return False
        timeout = min(MAX_TIMEOUT_S, BASE_TIMEOUT_S + PER_RESOLVE_S)
        future = self.app.safe(
            self.app.browser.scan_tvtun_tab, entry.url, timeout, (prog_id,), 0
        )
        if future is None:
            return False   # eroare la lansare: nu lăsăm un slot blocat
        self.slots[entry.key] = ScanSlot(
            future, time.monotonic(), manual=False, timeout=timeout,
            individual=True, prog_id=prog_id,
        )
        self.app.log_line(Kind.INFO, f"{entry.display_name}: rezolv programul {prog_id}...")
        self.tab.refresh_row(entry.key)
        return True

    def _start_manual(self) -> None:
        if (
            self.slots
            or not self.manual_queue
            or self.app.browser_state != "ready"
            or time.monotonic() < self._next_manual_start
        ):
            return
        key, ids = self.manual_queue.pop(0)
        entry = self.store.get(key)
        if entry is None:
            return
        if self._launch(entry, manual=True, resolve_ids=ids):
            self._next_manual_start = time.monotonic() + random.uniform(*MANUAL_STAGGER_S)
        else:
            self.manual_queue.clear()   # Chrome nu rulează: nu lăsăm coada să se acumuleze

    def _schedule_scans(self) -> None:
        if self.slots or self.app.browser_state != "ready":
            return

        remaining = self.monitor.pause_remaining()
        if remaining > 0:
            if self._announced_pause != self.monitor.paused_until:
                self._announced_pause = self.monitor.paused_until
                self.app.log_line(
                    Kind.WARNING,
                    f"Scanări TvTun suspendate {format_wait(remaining)}: {self.monitor.pause_reason}.",
                )
            return

        key = self.monitor.pick_refresh(self.store.entries, self.store, max_inflight=1)
        entry = self.store.get(key) if key else None
        if entry is not None:
            self._launch(entry, manual=False)

    # ---------- scanări terminate ----------

    def _harvest(self) -> None:
        for key, slot in list(self.slots.items()):
            # Rezoluțiile individuale folosesc timeout-ul lor local exact;
            # scanările normale/manuale păstrează toleranța de 30 secunde.
            tolerance = 0 if slot.individual else 30
            overdue = time.monotonic() - slot.started > slot.timeout + tolerance
            if not (slot.future.done() or overdue):
                continue

            del self.slots[key]

            try:
                self._finish_slot(key, slot)
            except Exception as exc:  # noqa: BLE001 - un slot care nu se poate procesa nu are voie să lase blocaje
                # Fără asta, un `inflight` rămas în Monitor ar opri pentru totdeauna capturile automate.
                self.monitor.inflight.discard(key)
                self.dirty = True
                self.app.log_line(Kind.ERROR, f"TvTun: eroare la procesarea scanării «{key}»: {exc}")

    def _finish_slot(self, key: str, slot: ScanSlot) -> None:
        if slot.individual:
            if slot.future.done():
                self._resolve_finished(key, slot)
            else:
                # Timeout local: Future încă rulează
                cancelled = slot.future.cancel()
                if cancelled:
                    self._resolve_cancelled(key, slot)
                else:
                    self._resolve_timed_out(key, slot)
        else:
            # Scanare normală: comportamentul rămâne neschimbat
            if not slot.future.done():
                slot.future.cancel()
            self._scan_finished(key, slot)

    def _resolve_cancelled(self, key: str, slot: ScanSlot) -> None:
        entry = self.store.get(key)
        name = entry.display_name if entry else key
        self.app.log_line(Kind.INFO, f"{name}: rezoluția {slot.prog_id} a fost anulată.")

    def _resolve_timed_out(self, key: str, slot: ScanSlot) -> None:
        entry = self.store.get(key)
        name = entry.display_name if entry else key
        self.app.log_line(Kind.WARNING, f"{name}: rezoluția {slot.prog_id} a expirat (timeout).")
        if entry:
            self._resolve_results.put(VodResolveResult(
                entry_key=key, prog_id=slot.prog_id,
                success=False, reason="rezoluția a expirat (timeout local)",
            ))
            self.tab.refresh_row(key)

    def _resolve_finished(self, key: str, slot: ScanSlot) -> None:
        """Procesează rezultatul unei rezoluții individuale VOD."""
        entry = self.store.get(key)
        name = entry.display_name if entry else key

        if entry is None:
            self.app.log_line(Kind.WARNING, f"{name}: canalul a fost șters înainte de finalizarea rezoluției {slot.prog_id}.")
            return

        if slot.future.cancelled():
            self.app.log_line(Kind.INFO, f"{name}: rezoluția {slot.prog_id} a fost anulată.")
            return

        try:
            result = slot.future.result(timeout=0)
        except (Exception, asyncio.CancelledError) as exc:
            self.app.log_line(Kind.WARNING, f"{name}: eroare la rezoluția {slot.prog_id}: {exc}")
            self._resolve_results.put(VodResolveResult(
                entry_key=key, prog_id=slot.prog_id, success=False, reason=f"eroare: {exc}",
            ))
            self.tab.refresh_row(key)
            return

        scan_reason = result.get("reason") or ""
        vod_list = result.get("vod") or []
        matches = [v for v in vod_list if str(v.get("prog_id", "")).strip() == slot.prog_id]

        if len(matches) > 1:
            outcome = VodResolveResult(entry_key=key, prog_id=slot.prog_id, success=False, reason="ambiguu")
            self._resolve_results.put(outcome)
        elif not matches:
            outcome = VodResolveResult(entry_key=key, prog_id=slot.prog_id, success=False, reason=scan_reason or "negăsit")
            self._resolve_results.put(outcome)
            self.app.log_line(Kind.WARNING, f"{name}: rezoluția {slot.prog_id} -> eșuată ({outcome.reason}).")
        else:
            vod_entry = matches[0]
            stream_url = str(vod_entry.get("stream_url", "")).strip()
            referer = str(vod_entry.get("referer", "")).strip()
            title = str(vod_entry.get("title", "")).strip()

            if not is_http_url(stream_url):
                reason = ("URL gol pentru programul solicitat" if not stream_url else "URL invalid pentru programul solicitat")
                outcome = VodResolveResult(entry_key=key, prog_id=slot.prog_id, title=title, referer=referer, success=False, reason=reason)
                self._resolve_results.put(outcome)
                self.app.log_line(Kind.WARNING, f"{name}: rezoluția {slot.prog_id} -> eșuată ({reason}).")
            else:
                outcome = VodResolveResult(entry_key=key, prog_id=slot.prog_id, title=title, stream_url=stream_url, referer=referer, success=True)
                self._resolve_results.put(outcome)
                self.app.log_line(Kind.INFO, f"{name}: rezoluția {slot.prog_id} -> reușită.")

        self.tab.refresh_row(key)

    def _spawn_vod_check_from_resolve(self, result: VodResolveResult) -> None:
        """FAZA 3D.1: Pornește verificarea HTTP pentru un rezultat VOD rezolvat cu succes.

        Validează înainte de a porni: canalul există în store, programul `prog_id`
        există în `entry.items`, URL-ul este HTTP/HTTPS valid, rezultatul e `success=True`.
        Rezultatul verificării (fără a modifica store-ul) e pus în coada internă
        `self._vod_check_results`, consumabil ulterior prin `get_vod_check_results()`.
        Nu se apelează `apply_scan()` / `apply_item_check()` / `Monitor`.
        Respectă limita globală `recheck_workers` printr-un executor comun.
        """
        # Validare: canalul trebuie să existe în store
        entry = self.store.get(result.entry_key)
        if entry is None:
            self.app.log_line(
                Kind.WARNING,
                f"VOD {result.entry_key}:{result.prog_id} — canalul nu mai există, nu se pornește verificarea.",
            )
            return

        # Validare: programul trebuie să existe în lista de itemuri VOD
        item = next((i for i in entry.items if i.prog_id == result.prog_id), None)
        if item is None:
            self.app.log_line(
                Kind.WARNING,
                f"VOD {result.entry_key}:{result.prog_id} — programul nu mai există în itemuri, nu se pornește verificarea.",
            )
            return

        # Validare: URL-ul trebuie să fie HTTP/HTTPS valid
        if not result.stream_url or not is_http_url(result.stream_url):
            return

        timeout = self.app.settings.recheck_timeout_s

        # Identificator unic cu prefix explicit pentru verificările nou rezolvate
        check_id = f"vod-resolve:{result.entry_key}:{result.prog_id}"
        if check_id in self.checking:
            return
        self.checking.add(check_id)

        def run() -> None:
            try:
                res = check_stream(result.stream_url, result.referer, timeout)
                self._vod_check_results.put(VodCheckResult(
                    entry_key=result.entry_key,
                    prog_id=result.prog_id,
                    stream_url=result.stream_url,
                    referer=result.referer,
                    success=result.success,
                    status=res.status,
                    detail=res.detail,
                    reason=result.reason,
                ))
            except Exception as exc:  # noqa: BLE001 - excepția workerului devine un rezultat ST_ERROR
                self._vod_check_results.put(VodCheckResult(
                    entry_key=result.entry_key,
                    prog_id=result.prog_id,
                    stream_url=result.stream_url,
                    referer=result.referer,
                    success=result.success,
                    status=ST_ERROR,
                    detail=f"excepție worker: {exc}",
                    reason=result.reason,
                ))
            finally:
                self.checking.discard(check_id)

        if not self._submit_shared_check(check_id, run):
            self.checking.discard(check_id)

    def get_resolve_results(self, limit: int = 0) -> list[VodResolveResult]:
        """Preluă rezultatele rezoluțiilor individuale din coada internă.

        `limit=0` = toate rezultatele disponibile; `limit>0` = maximum `limit` rezultate.
        Rezultatele preluate sunt eliminate din coadă (consum unic).
        """
        results: list[VodResolveResult] = []
        while True:
            try:
                r = self._resolve_results.get_nowait()
            except queue.Empty:
                break
            results.append(r)
            if limit > 0 and len(results) >= limit:
                break
        return results

    def get_vod_check_results(self, limit: int = 0) -> list[VodCheckResult]:
        """Preluă rezultatele verificărilor HTTP VOD din coada internă (FAZA 3D).

        `limit=0` = toate rezultatele disponibile; `limit>0` = maximum `limit` rezultate.
        Rezultatele preluate sunt eliminate din coadă (consum unic).
        """
        results = []
        while True:
            try:
                r = self._vod_check_results.get_nowait()
            except queue.Empty:
                break
            results.append(r)
            if limit > 0 and len(results) >= limit:
                break
        return results

    def _scan_finished(self, key: str, slot: ScanSlot) -> None:
        entry = self.store.get(key)
        if entry is None:
            self.monitor.abort_capture(key)
            return
        if slot.future.cancelled():
            if not slot.manual:
                self.monitor.abort_capture(key, entry)
            return

        try:
            result = slot.future.result(timeout=0)
        except (Exception, asyncio.CancelledError) as exc:  # noqa: BLE001
            result = {"reason": str(exc) or "eroare engine", "mode": "", "vod": []}

        self.dirty = True
        reason = result.get("reason") or ""
        mode = result.get("mode") or ""
        has_listing = mode == MODE_VOD and bool(result.get("vod"))
        has_live = mode == MODE_LIVE and bool(result.get("live_url"))
        ok = has_listing or has_live
        name = entry.display_name

        entry.apply_scan(result)

        if ok:
            if not slot.manual:
                self.monitor.on_capture_result(key, entry, entry, captured=True)
            if has_listing:
                resolved = sum(1 for item in entry.items if item.stream_url)
                entry.apply_check(ST_OK, f"{len(entry.items)} programe")
                self.monitor.on_check(entry, entry, ST_OK)   # reprogramează următoarea scanare
                self.app.log_line(
                    Kind.INFO,
                    f"{name}: VOD, {len(entry.items)} programe ({resolved} cu stream)"
                    + (f" — parțial: {reason}" if reason else "."),
                )
                # Streamul rezolvat nu înseamnă stream care merge: îl verificăm imediat (HTTP), la fel ca la LIVE.
                self._spawn_vod_checks([(key, item) for item in entry.items
                                        if item.stream_url and item.status == ST_UNKNOWN])
            else:
                self.app.log_line(
                    Kind.INFO,
                    f"{name}: LIVE"
                    + (f", acum: {entry.now_title}" if entry.now_title else "")
                    + "; verific streamul.",
                )
                self._spawn_check(entry)
            self.tab.refresh_row(key)
            # Declanșează sincronizarea centrală pentru orice schimbare relevantă a canalului
            # (succes: stream nou; eșec: stare actualizată la server).
            if entry is not None and hasattr(self.app, "central_sync"):
                self.app.central_sync.sync_source("tvtun")
            return

        # --- eșec ---
        entry.apply_check(ST_DEAD, reason or "nimic prins")
        if slot.manual:
            self.app.log_line(Kind.WARNING, f"{name}: scanarea a eșuat ({reason or 'nimic prins'}).")
            if reason.lower().startswith("anti-bot"):
                self.monitor.note_antibot()
                self.app.log_line(
                    Kind.WARNING,
                    "Protecție anti-bot detectată pe TvTun: scanările automate se opresc ~30 min.",
                )
        else:
            limit = self.monitor.policy.max_attempts
            decision = self.monitor.on_capture_result(key, entry, entry, captured=False, reason=reason)
            if decision == "retry":
                wait = seconds_until(entry.refresh_due, self.monitor.clock())
                self.app.log_line(
                    Kind.WARNING,
                    f"{name}: scanarea {entry.attempts}/{limit} a eșuat ({reason}); reîncerc peste ~{format_wait(wait)}.",
                )
            else:
                wait = seconds_until(entry.next_check, self.monitor.clock())
                self.app.log_line(
                    Kind.WARNING,
                    f"{name}: scanarea {limit}/{limit} a eșuat ({reason}). Renunț pentru moment; "
                    f"reiau peste {format_wait(wait)}.",
                )
        self._maybe_sync_central()
        self.tab.refresh_row(key)

    # ---------- verificări HTTP (canale LIVE) ----------

    def _schedule_checks(self) -> None:
        # Un worker face put(rezultat) și abia apoi discard(id). Luăm deci instantaneul `checking`
        # ÎNAINTE să consumăm rezultatele: orice id absent din el are rezultatul deja în coadă, iar
        # aplicându-l acum canalul nu mai apare «datorat» (altfel s-ar verifica a doua oară).
        in_flight = set(self.checking)
        self._drain_checks()
        busy = in_flight | {key for key, _ids in self.manual_queue} | set(self.slots)

        # LIVE checks
        due = self.monitor.due_checks(self.store.entries, self.store, exclude=busy, limit=MAX_CHECKS_PER_TICK)

        # VOD checks
        vod_due = self.monitor.due_vod_items(self.store.entries, self.store, exclude=busy, limit=MAX_CHECKS_PER_TICK)
        vod_due = [(key, item) for key, item in vod_due if f"{key}:{item.prog_id}" not in in_flight]

        live: list[TvTunEntry] = []
        for key in due:
            entry = self.store.get(key)
            if entry is None:
                continue
            if entry.mode == MODE_LIVE and entry.live_url:
                live.append(entry)
            else:
                self.monitor.on_check(entry, entry, ST_DEAD)
                self.dirty = True
        self._spawn_checks(live)

        # VOD processing
        self._spawn_vod_checks(vod_due)

    def _spawn_check(self, entry: TvTunEntry) -> None:
        """Verificarea unui canal LIVE de după scanare. Trece prin `_spawn_checks`, deci cheia e în
        `checking` cât durează verificarea (altfel planificatorul ar porni o a doua captură în paralel)."""
        self._spawn_checks([entry])

    def _do_spawn_check(self, key: str, url: str, referer: str) -> None:
        timeout = self.app.settings.recheck_timeout_s
        try:
            res = check_stream(url, referer, timeout)
            self._results.put((key, None, res))
        except Exception:
            self._results.put((key, None, CheckResult(ST_ERROR, "eroare la verificare", 0)))
        finally:
            self.checking.discard(key)

    def _spawn_vod_check(self, key: str, item) -> None:
        """Pornește verificarea unui singur item VOD (folositorii: teste / interfețe)."""
        self._spawn_vod_checks([(key, item)])

    def _spawn_vod_checks(self, due: list[tuple[str, object]]) -> int:
        """Rulează verificările VOD datorate în executorul partajat. Întoarce câte au pornit."""
        items = [(key, item) for key, item in due
                 if item.stream_url and f"{key}:{item.prog_id}" not in self.checking]
        if not items:
            return 0

        timeout = self.app.settings.recheck_timeout_s
        started = 0
        for key, vod in items:
            check_id = f"{key}:{vod.prog_id}"
            self.checking.add(check_id)
            if self._submit_shared_check(check_id, self._do_spawn_vod_check, key, vod, timeout):
                started += 1
            else:
                self.checking.discard(check_id)
        return started

    def check_items(self, entry: TvTunEntry, items) -> int:
        """Verificare HTTP la cerere a streamurilor VOD date (fără o nouă rezolvare). Întoarce câte au pornit."""
        return self._spawn_vod_checks([(entry.key, item) for item in items])

    def _do_spawn_vod_check(self, key: str, vod, timeout: float) -> None:
        try:
            res = check_stream(vod.stream_url, vod.referer, timeout)
            self._results.put((key, vod.prog_id, res))
        except Exception:
            self._results.put((key, vod.prog_id, CheckResult(ST_ERROR, "eroare la verificare", 0)))
        finally:
            self.checking.discard(f"{key}:{vod.prog_id}")

    def _spawn_checks(self, entries: list[TvTunEntry]) -> None:
        items = [(e.key, e.live_url, e.live_referer) for e in entries
                 if e.live_url and e.key not in self.checking]
        if not items:
            return

        for key, url, referer in items:
            self.checking.add(key)
            if not self._submit_shared_check(key, self._do_spawn_check, key, url, referer):
                self.checking.discard(key)

    def _drain_checks(self) -> None:
        while True:
            try:
                key, prog_id, result = self._results.get_nowait()
            except queue.Empty:
                return
            try:
                self._check_finished(key, prog_id, result)
            except Exception as exc:  # noqa: BLE001 - un rezultat defect nu are voie să lase id-ul blocat
                self.checking.discard(key if prog_id is None else f"{key}:{prog_id}")
                self.app.log_line(Kind.ERROR, f"TvTun: eroare la procesarea verificării «{key}»: {exc}")

    def _check_finished(self, key: str, prog_id: str | None, result: CheckResult) -> None:
        # VOD check
        if prog_id is not None:
            entry = self.store.get(key)
            if entry is None:
                self.checking.discard(f"{key}:{prog_id}")
                return
            item = next((i for i in entry.items if i.prog_id == prog_id), None)
            previous = item.status if item is not None else None
            entry.apply_item_check(prog_id, result.status, result.detail)
            self.checking.discard(f"{key}:{prog_id}")
            if item is not None and previous != result.status:
                label = f"{entry.display_name} · {item.title}"
                if result.status == ST_OK:
                    self.app.log_line(Kind.INFO, f"{label}: stream VOD verificat, funcționează.")
                else:
                    self.app.log_line(Kind.WARNING,
                                      f"{label}: stream VOD nu merge ({result.detail or result.status}).")
            # Schedule next check for the item
            interval = self.monitor.interval_s(entry)
            if interval is not None:
                item = next((i for i in entry.items if i.prog_id == prog_id), None)
                if item:
                    next_ts = self.monitor.clock() + self.monitor._jittered(interval)
                    item.next_check = _iso(next_ts)
            self.dirty = True
            self.tab.refresh_row(key)
            return

        # LIVE check
        self.checking.discard(key)
        entry = self.store.get(key)
        if entry is None:
            return
        entry.apply_check(result.status, result.detail)
        self.dirty = True
        if not self.enabled:
            self.tab.refresh_row(key)
            return

        was_down = entry.attempts > 0 or entry.giveups > 0
        decision = self.monitor.on_check(entry, entry, result.status)
        name = entry.display_name
        limit = self.monitor.policy.max_attempts

        if decision == "outage":
            self.app.log_line(
                Kind.WARNING,
                f"{name}: streamul LIVE nu mai merge ({result.detail or result.status}). "
                f"Scanez din nou (max {limit}, la câte 1-2 min distanță).",
            )
        elif decision == "retry":
            wait = seconds_until(entry.refresh_due, self.monitor.clock())
            self.app.log_line(
                Kind.WARNING,
                f"{name}: încă nefuncțional după scanare; reîncerc peste ~{format_wait(wait)} "
                f"({entry.attempts}/{limit} încercate).",
            )
        elif decision == "giveup":
            wait = seconds_until(entry.next_check, self.monitor.clock())
            self.app.log_line(
                Kind.WARNING, f"{name}: renunț pentru moment; reverific peste {format_wait(wait)}."
            )
        elif decision == "ok":
            self._net_warned = False
            if was_down:
                self.app.log_line(Kind.INFO, f"{name}: din nou funcțional.")
        elif decision == "network" and not self._net_warned:
            self._net_warned = True
            self.app.log_line(
                Kind.WARNING,
                f"Eroare de rețea la verificarea «{name}» (internetul tău?). Nu pornesc scanări "
                "pentru erori de rețea; reverific în 1-2 min.",
            )
        self.tab.refresh_row(key)

    # --------------------------------------------------------
    # text pentru interfață
    # --------------------------------------------------------

    def _maybe_sync_central(self) -> None:
        """Declanșează o sincronizare centrală neblocantă pentru sursa «tvtun»."""
        central = getattr(self.app, "central_sync", None)
        if central is not None:
            central.sync_source("tvtun")

    def row_status(self, entry: TvTunEntry) -> str:
        if entry.key in self.slots:
            slot = self.slots[entry.key]
            if slot.individual:
                return f"rezolv programul {slot.prog_id}…"
            return "scanez acum…" if slot.manual else f"scanare {entry.attempts}/{self.monitor.policy.max_attempts}…"
        if any(key == entry.key for key, _ids in self.manual_queue):
            return "în coadă"
        if not self.enabled:
            return ""
        return self.monitor.status_text(entry, entry)

    def summary(self) -> str:
        parts = ["Scanare automată activă" if self.enabled else "Scanare automată oprită"]
        if self.slots:
            parts.append("1 tab deschis")
        if self.manual_queue:
            parts.append(f"{len(self.manual_queue)} în coadă")
        quiet_left, quiet_end = self.monitor.quiet_info()
        if quiet_left > 0:
            parts.append(f"pauză orară până la {quiet_end}")
        pause = self.monitor.pause_remaining()
        if pause > 0:
            parts.append(f"scanări suspendate {format_wait(pause)} ({self.monitor.pause_reason})")
        return "  ·  ".join(parts)
