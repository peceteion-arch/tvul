"""Observare CDP a traficului de pe pagina Chrome existentă.

Un `requestWillBeSent` = un *hop*; redirect-urile reutilizează același
`requestId`, deci fiecare eveniment e un hop separat, ordonat după apariție.

`requestWillBeSentExtraInfo` și `responseReceivedExtraInfo` nu poartă
identificator de hop, iar documentația CDP spune explicit că nu există
garanție privind ordinea lor față de evenimentul principal și că nu orice
`requestWillBeSent` are ExtraInfo. De aceea un ExtraInfo este asociat unui hop
doar când asocierea este demonstrabilă (vezi `CdpCorrelator`); altfel rămâne
neasociat și nu modifică niciun hop.
"""

from __future__ import annotations
from typing import Any, Callable
from .candidates import _clean, mask_url


def _header_ci(headers: Any, key: str) -> str:
    if not headers or not isinstance(headers, dict):
        return ""
    for k, v in headers.items():
        if str(k).lower() == key.lower():
            return str(v)
    return ""


def _initiator_url_as_string(raw: Any) -> str:
    if isinstance(raw, dict):
        return raw.get("url") or raw.get("origin") or ""
    return _clean(str(raw)) if isinstance(raw, str) else ""


def _empty_response(frame_id: str, frame_url: str) -> dict[str, Any]:
    return {"url": "", "status": 0, "content_type": "",
            "frame_id": frame_id, "frame_url": frame_url, "is_redirect": False}


class CdpCorrelator:
    """Corelează evenimentele CDP în hopuri per `requestId`.

    Structuri:
      - `_hops[rid]`: lista hopurilor (request + response).
      - `_slots[rid]`: câte un slot `request` per hop (creat la
        `requestWillBeSent`) și, când răspunsul poate primi ExtraInfo, un slot
        `response`. Un slot primește cel mult un eveniment. Câmpuri: `kind`,
        `hop`, `event`, `closed`, `lost`, `reason`.
      - `_extra_request_queue` / `_extra_response_queue`: waiteri, adică hopuri
        pentru care CDP a confirmat că ExtraInfo va fi sau a fost emis
        (`redirectHasExtraInfo=True`). Un waiter ține cont de un slot deschis.
      - `_pending_extra[rid]`: evenimente ExtraInfo neasociate.

    Regula de asociere (aceeași pentru request și response):
      Un ExtraInfo este asociat unui slot doar dacă (1) există exact un slot
      deschis, fără eveniment, de tipul respectiv în acel `requestId` și niciun
      alt hop cunoscut fără slot de acel tip (hop în curs, încă fără
      `responseReceived`), (2) nu
      există alt eveniment neasociat de același tip care ar concura pentru el
      și (3) niciun slot de acel tip nu e `lost` (evacuat sau stale). Ordinea
      în coadă NU contează: nu există asociere FIFO. Dacă regula nu e
      îndeplinită, evenimentul rămâne în `_pending_extra`. Neasociatele sunt
      reevaluate când apare sau se închide un slot din motive de protocol
      (`hasExtraInfo=False`, `redirectHasExtraInfo` fals/absent).
      Un waiter fără slot valid (slot închis, deja asociat sau lipsă) este
      eliminat, hopul său este marcat `lost` (motiv "stale"), iar evenimentul
      care a găsit waiterul rămâne neasociat; nici evenimentele ulterioare sau
      pending nu mai sunt asociate automat în acel `requestId` pentru tipul
      respectiv.

    Stări distincte ale unui slot:
      - închis de protocol: `closed=True`, `lost=False`, fără waiter; hopul nu
        va primi ExtraInfo și nu blochează asocierea pentru alte hopuri;
      - asociat: `event` setat; nu se modifică și nu se reutilizează;
      - pierdut: `lost=True` (`reason` "evicted" sau "stale"); blochează.

    Închiderea sloturilor:
      - `hasExtraInfo=False` (responseReceived) închide doar slotul `response`
        al hopului curent; slotul `request` rămâne deschis.
      - `redirectHasExtraInfo` diferit de True închide ambele sloturi ale
        hopului anterior redirectului; True le păstrează deschise ca waiteri.
      - Un slot închis nu se redeschide. Un eveniment deja asociat nu se
        modifică și nu se mută.

    Evacuarea (deterministă, aceeași ordine pentru limita per `requestId` și
    cea globală): se elimină cea mai veche intrare, după ordinea reală de
    inserare în `_global_order`, comună tuturor celor trei structuri. Un
    waiter eliminat își închide și slotul (marcat `lost`); cât timp există un
    slot `lost` de un tip, în acel `requestId` nu se mai face asociere
    automată pentru tipul respectiv, fiindcă evenimentul poate aparține hopului
    abandonat. `max_pending_per_rid` și `max_global_pending` numără pending +
    ambele cozi.

    `max_requests` limitează numărul de `requestId` urmărite (cu cerere sau
    doar cu ExtraInfo); cel mai vechi este uitat primul.
    """

    def __init__(self, max_requests: int = 500, max_pending_per_rid: int = 20,
                 max_global_pending: int = 2000) -> None:
        self.max_requests = max_requests
        self.max_pending_per_rid = max_pending_per_rid
        self.max_global_pending = max_global_pending
        self.requests: dict[str, dict[str, Any]] = {}
        self.responses: dict[str, dict[str, Any]] = {}
        self._frames: dict[str, str] = {}
        self._hops: dict[str, list[dict[str, Any]]] = {}
        self._slots: dict[str, list[dict[str, Any]]] = {}
        self._pending_extra: dict[str, list[dict[str, Any]]] = {}
        self._extra_request_queue: dict[str, list[int]] = {}
        self._extra_response_queue: dict[str, list[int]] = {}
        # Ordinea de inserare a tuturor intrărilor din cele trei structuri:
        # (rid, "pending" | "request" | "response", item sau hop).
        self._global_order: list[tuple[str, str, Any]] = []
        self._seq = 0
        # requestId-uri urmărite, în ordinea primei apariții.
        self._seen: dict[str, None] = {}

    # ---------------------------------------------------------------- helpers

    def _last_hop(self, rid: str) -> int:
        return len(self._hops.get(rid, [])) - 1

    def _queue(self, kind: str) -> dict[str, list[int]]:
        return self._extra_request_queue if kind == "request" else self._extra_response_queue

    def _slot(self, rid: str, kind: str, hop: int) -> dict[str, Any] | None:
        for s in self._slots.get(rid, []):
            if s["kind"] == kind and s["hop"] == hop:
                return s
        return None

    def _new_slot(self, rid: str, kind: str, hop: int, closed: bool = False) -> dict[str, Any]:
        slot = {"kind": kind, "hop": hop, "event": None, "closed": closed,
                "lost": False, "reason": None}
        self._slots.setdefault(rid, []).append(slot)
        return slot

    def _open_slots(self, rid: str, kind: str) -> list[dict[str, Any]]:
        return [s for s in self._slots.get(rid, [])
                if s["kind"] == kind and s["event"] is None and not s["closed"]]

    def _unique_open_slot(self, rid: str, kind: str) -> dict[str, Any] | None:
        """Slotul unic posibil pentru un ExtraInfo, sau None dacă e ambiguu.

        Candidați: sloturile deschise fără eveniment și hopurile cunoscute care
        nu au încă slot de acel tip (hop în curs, fără `responseReceived`):
        un astfel de hop poate primi ExtraInfo înaintea evenimentului principal.
        """
        if any(s["kind"] == kind and s["lost"] for s in self._slots.get(rid, [])):
            return None
        open_slots = self._open_slots(rid, kind)
        undecided = sum(1 for h in range(len(self._hops.get(rid, [])))
                        if self._slot(rid, kind, h) is None)
        if len(open_slots) == 1 and undecided == 0:
            return open_slots[0]
        return None

    def _touch(self, rid: str) -> None:
        self._seen.setdefault(rid, None)

    def _sync_current_state(self, rid: str) -> None:
        hops = self._hops.get(rid, [])
        if not hops:
            return
        last = hops[-1]
        self.requests[rid] = dict(last["request"])
        self.responses[rid] = dict(last["response"])

    def _apply_request_extra(self, rid: str, hop: int, event: dict[str, Any]) -> None:
        hops = self._hops.get(rid, [])
        if not (0 <= hop < len(hops)):
            return
        ref = _clean(_header_ci(event.get("headers") or {}, "referer"))
        if ref:
            hops[hop]["request"]["referer"] = ref

    def _apply_response_extra_fields(self, rid: str, hop: int, event: dict[str, Any]) -> None:
        hops = self._hops.get(rid, [])
        if not (0 <= hop < len(hops)):
            return
        target = hops[hop]["response"]
        ct = _clean(_header_ci(event.get("headers") or {}, "content-type"))
        if ct:
            target["content_type"] = ct
        try:
            status = int(event.get("statusCode") or 0)
        except (TypeError, ValueError):
            status = 0
        if status:
            target["status"] = status

    def _reapply_response_extra(self, rid: str, hop: int) -> None:
        """Re-aplică ExtraInfo-ul deja asociat când răspunsul hopului e rescris."""
        slot = self._slot(rid, "response", hop)
        if slot and slot["event"] is not None:
            self._apply_response_extra_fields(rid, hop, slot["event"])

    def _associate(self, rid: str, slot: dict[str, Any], event: dict[str, Any]) -> None:
        kind, hop = slot["kind"], slot["hop"]
        slot["event"] = event
        self._drop_waiter(rid, kind, hop)
        if kind == "request":
            self._apply_request_extra(rid, hop, event)
        else:
            self._apply_response_extra_fields(rid, hop, event)
        if hop == self._last_hop(rid):
            self._sync_current_state(rid)

    # ------------------------------------------------- pending / waiteri / ordine

    def _order_remove(self, rid: str, struct: str, ref: Any) -> None:
        for i, (r, s, x) in enumerate(self._global_order):
            if r == rid and s == struct and (x is ref or (not isinstance(x, dict) and x == ref)):
                del self._global_order[i]
                return

    def _add_pending(self, rid: str, kind: str, event: dict[str, Any]) -> None:
        """Păstrează un ExtraInfo neasociat și aplică limitele."""
        self._seq += 1
        item = {"kind": kind, "event": event, "seq": self._seq}
        self._pending_extra.setdefault(rid, []).append(item)
        self._global_order.append((rid, "pending", item))
        self._enforce_per_rid_limit(rid)
        self._enforce_global_limit()

    def _remove_pending(self, rid: str, item: dict[str, Any]) -> None:
        lst = self._pending_extra.get(rid)
        if not lst:
            return
        for i, p in enumerate(lst):
            if p is item:
                del lst[i]
                break
        if not lst:
            self._pending_extra.pop(rid, None)
        self._order_remove(rid, "pending", item)

    def _add_to_queue(self, rid: str, structure: str, hop: int) -> None:
        """Înregistrează un waiter (fără duplicate) și aplică limitele."""
        q = self._queue(structure)
        if hop in q.get(rid, []):
            return
        q.setdefault(rid, []).append(hop)
        self._global_order.append((rid, structure, hop))
        self._enforce_per_rid_limit(rid)
        self._enforce_global_limit()

    def _drop_waiter(self, rid: str, kind: str, hop: int) -> bool:
        """Scoate waiterul din coadă și din ordinea globală; nu atinge slotul."""
        q = self._queue(kind)
        lst = q.get(rid)
        if not lst or hop not in lst:
            return False
        lst.remove(hop)
        if not lst:
            q.pop(rid, None)
        self._order_remove(rid, kind, hop)
        return True

    def _mark_lost(self, rid: str, kind: str, hop: int, reason: str) -> None:
        """Marchează hopul ca abandonat (`reason`: "evicted" | "stale").

        Spre deosebire de închiderea de protocol (`closed` fără `lost`), un slot
        `lost` nu garantează că hopul nu va primi ExtraInfo; cât timp există,
        asocierea automată pentru `kind` în acest `requestId` este blocată.
        Slotul lipsă este recreat ca marcaj. Evenimentul asociat nu se modifică.
        """
        slot = self._slot(rid, kind, hop)
        if slot is None:
            slot = self._new_slot(rid, kind, hop)
        slot["closed"] = True
        slot["lost"] = True
        slot["reason"] = reason

    def _purge_stale_waiters(self, rid: str, kind: str) -> bool:
        """Elimină waiterii fără slot valid (închis, deja asociat sau lipsă) și
        marchează hopul `lost`/"stale". Returnează True dacă a eliminat vreunul."""
        purged = False
        for hop in list(self._queue(kind).get(rid, [])):
            slot = self._slot(rid, kind, hop)
            if slot is None or slot["closed"] or slot["event"] is not None:
                self._drop_waiter(rid, kind, hop)
                self._mark_lost(rid, kind, hop, "stale")
                purged = True
        return purged

    def _close_slot(self, rid: str, kind: str, hop: int) -> None:
        """Închide slotul `kind` al hopului (îl creează închis dacă lipsește) și
        elimină doar waiterul corespunzător. Un eveniment asociat rămâne."""
        s = self._slot(rid, kind, hop)
        if s is None:
            s = self._new_slot(rid, kind, hop)
        s["closed"] = True
        self._drop_waiter(rid, kind, hop)

    def _close_hop(self, rid: str, hop: int) -> None:
        """Închide ambele sloturi ale hopului anterior unui redirect fără
        `redirectHasExtraInfo=True`."""
        self._close_slot(rid, "request", hop)
        self._close_slot(rid, "response", hop)

    def _expect(self, rid: str, kind: str, hop: int) -> None:
        """CDP a confirmat ExtraInfo pentru hop: slot deschis + waiter. Nu redeschide."""
        slot = self._slot(rid, kind, hop)
        if slot is None:
            if kind == "request":
                return
            slot = self._new_slot(rid, kind, hop)
        if slot["event"] is not None or slot["closed"]:
            return
        self._add_to_queue(rid, kind, hop)

    def _delete_entry(self, rid: str, struct: str, ref: Any) -> None:
        """Evacuează o intrare. Un waiter își închide și slotul (marcat `lost`)."""
        if struct == "pending":
            self._remove_pending(rid, ref)
            return
        if self._drop_waiter(rid, struct, ref):
            slot = self._slot(rid, struct, ref)
            if slot is not None and slot["event"] is None and not slot["closed"]:
                self._mark_lost(rid, struct, ref, "evicted")

    def _rid_total(self, rid: str) -> int:
        return (len(self._pending_extra.get(rid, []))
                + len(self._extra_request_queue.get(rid, []))
                + len(self._extra_response_queue.get(rid, [])))

    def _evict_oldest(self, rid: str | None = None) -> bool:
        for r, s, x in self._global_order:
            if rid is None or r == rid:
                self._delete_entry(r, s, x)
                return True
        return False

    def _enforce_per_rid_limit(self, rid: str) -> None:
        while self._rid_total(rid) > self.max_pending_per_rid:
            if not self._evict_oldest(rid):
                break

    def _enforce_global_limit(self) -> None:
        while len(self._global_order) > self.max_global_pending:
            if not self._evict_oldest():
                break

    # ---------------------------------------------------------------- asociere

    def _handle_extra(self, rid: str, kind: str, event: dict[str, Any]) -> bool:
        """Asociază ExtraInfo doar dacă e demonstrabil; altfel îl păstrează neasociat."""
        stale = self._purge_stale_waiters(rid, kind)
        competing = any(p["kind"] == kind for p in self._pending_extra.get(rid, []))
        slot = self._unique_open_slot(rid, kind)
        if slot is not None and not stale and not competing:
            self._associate(rid, slot, event)
            return True
        self._add_pending(rid, kind, event)
        return False

    def _resolve(self, rid: str, kind: str) -> None:
        """Asociază un eveniment neasociat când e singurul și există un singur slot."""
        pend = [p for p in self._pending_extra.get(rid, []) if p["kind"] == kind]
        if len(pend) != 1:
            return
        slot = self._unique_open_slot(rid, kind)
        if slot is None:
            return
        self._remove_pending(rid, pend[0])
        self._associate(rid, slot, pend[0]["event"])

    def _resolve_all(self, rid: str) -> None:
        self._resolve(rid, "request")
        self._resolve(rid, "response")

    # ---------------------------------------------------------------- events

    def on_request_will_be_sent(self, event: dict[str, Any]) -> None:
        rid = event.get("requestId", "")
        if not rid:
            return
        self._touch(rid)
        request = event.get("request") or {}
        url = _clean(request.get("url") or "")
        method = _clean(request.get("method") or "GET")
        referer = _clean(_header_ci(request.get("headers") or {}, "referer"))
        init = _initiator_url_as_string(event.get("initiator"))
        resource_type = _clean(event.get("type") or "unknown")
        frame_id = event.get("frameId", "")
        frame_url = self._resolve_frame_url(frame_id)
        redir_resp = event.get("redirectResponse")
        hops = self._hops.setdefault(rid, [])
        prev_index = len(hops) - 1
        new_index = len(hops)

        self.requests[rid] = {
            "url": url, "method": method, "referer": referer,
            "initiator_url": init or (self.requests.get(rid) or {}).get("initiator_url", ""),
            "resource_type": resource_type,
        }
        hops.append({"request": dict(self.requests[rid]),
                     "response": _empty_response(frame_id, frame_url)})
        self._new_slot(rid, "request", new_index)

        if redir_resp:
            try:
                redir_status = int(redir_resp.get("status") or 302)
            except (TypeError, ValueError):
                redir_status = 302
            redir_dict = {"url": _clean(redir_resp.get("url", "")), "status": redir_status,
                          "content_type": "", "frame_id": frame_id, "frame_url": frame_url,
                          "is_redirect": True}
            if prev_index >= 0:
                hops[prev_index]["response"] = dict(redir_dict)
                self._reapply_response_extra(rid, prev_index)
                if event.get("redirectHasExtraInfo") is True:
                    self._expect(rid, "request", prev_index)
                    self._expect(rid, "response", prev_index)
                else:
                    self._close_hop(rid, prev_index)
            self._sync_current_state(rid)
            self.responses[rid] = dict(redir_dict)
        else:
            self._sync_current_state(rid)
        self._resolve_all(rid)
        self._evict()

    def on_request_extra_info(self, event: dict[str, Any]) -> None:
        rid = event.get("requestId", "")
        if not rid:
            return
        self._touch(rid)
        self._handle_extra(rid, "request", event)
        self._evict()

    def on_response_received(self, event: dict[str, Any]) -> dict[str, Any] | None:
        rid = event.get("requestId", "")
        resp_payload = event.get("response") or {}
        url = _clean(resp_payload.get("url") or "")
        if not url or not rid:
            return None
        try:
            status = int(resp_payload.get("status") or 0)
        except (TypeError, ValueError):
            status = 0
        ct = (_clean(_header_ci(resp_payload.get("headers") or {}, "content-type"))
              or _clean(resp_payload.get("mimeType") or resp_payload.get("mime") or ""))
        frame_id = event.get("frameId", "")
        resp_dict = {"url": url, "status": status, "content_type": ct, "is_redirect": False,
                     "frame_id": frame_id, "frame_url": self._resolve_frame_url(frame_id)}
        hops = self._hops.get(rid, [])
        cur = len(hops) - 1
        if cur >= 0:
            hops[cur]["response"] = dict(resp_dict)
            if self._slot(rid, "response", cur) is None:
                self._new_slot(rid, "response", cur)
            if event.get("hasExtraInfo") is False:
                self._close_slot(rid, "response", cur)
            self._reapply_response_extra(rid, cur)
            self._resolve(rid, "response")
        self._sync_current_state(rid)
        return self.build_meta(rid)

    def on_response_received_extra_info(self, event: dict[str, Any]) -> dict[str, Any] | None:
        rid = event.get("requestId", "")
        if not rid:
            return None
        self._touch(rid)
        self._handle_extra(rid, "response", event)
        self._evict()
        return self.build_meta(rid)

    def build_meta(self, rid: str) -> dict[str, Any] | None:
        req = self.requests.get(rid)
        resp = self.responses.get(rid)
        if not req or not resp or resp.get("is_redirect") or not resp.get("url"):
            return None
        return {
            "url": resp["url"], "referer": req.get("referer", ""), "method": req.get("method", "GET"),
            "status": resp["status"], "content_type": resp.get("content_type", ""),
            "resource_type": req.get("resource_type", "unknown").lower(),
            "frame_url": resp.get("frame_url") or self._resolve_frame_url(resp.get("frame_id", "")),
            "initiator_url": req.get("initiator_url", ""),
        }

    def set_frames(self, frames: list[dict[str, str]]) -> None:
        for f in frames or []:
            if fid := f.get("frameId"):
                self._frames[fid] = _clean(f.get("url", ""))

    def on_frame_navigated(self, event: dict[str, Any]) -> None:
        f = event.get("frame") or {}
        if fid := f.get("id"):
            self._frames[fid] = _clean(f.get("url", ""))

    def _resolve_frame_url(self, fid: str) -> str:
        return self._frames.get(fid, "")

    def forget(self, rid: str) -> None:
        for d in (self.requests, self.responses, self._hops, self._slots, self._pending_extra,
                  self._extra_request_queue, self._extra_response_queue, self._seen):
            d.pop(rid, None)
        self._global_order = [e for e in self._global_order if e[0] != rid]

    def _evict(self) -> None:
        """Uită cele mai vechi requestId-uri (cu cerere sau doar cu ExtraInfo)."""
        while len(self._seen) > self.max_requests:
            self.forget(next(iter(self._seen)))


class CdpObserver:
    def __init__(self, corr: CdpCorrelator | None = None) -> None:
        self.correlator = corr or CdpCorrelator()
        self._session: Any = None
        self._on_meta: Callable[[dict[str, Any]], None] | None = None
        self._emitted: dict[str, dict[str, Any]] = {}

    @property
    def session(self) -> Any:
        return self._session

    def set_on_meta(self, cb: Callable[[dict[str, Any]], None] | None) -> None:
        self._on_meta = cb

    async def attach(self, ctx: Any, page: Any) -> bool:
        try:
            self._session = await ctx.new_cdp_session(page)
            self._session.on("Network.requestWillBeSent", self.on_request_will_be_sent)
            self._session.on("Network.requestWillBeSentExtraInfo", self.on_request_extra_info)
            self._session.on("Network.responseReceived", self.on_response_received)
            self._session.on("Network.responseReceivedExtraInfo", self.on_response_received_extra_info)
            self._session.on("Page.frameNavigated", self.on_frame_navigated)
            await self._session.send("Network.enable")
            try:
                await self._session.send("Page.enable")
            except Exception:
                pass
            return True
        except Exception:
            await self.detach()
            return False

    async def detach(self) -> None:
        s = self._session
        self._session = None
        if not s:
            return
        for n, c in (("Network.requestWillBeSent", self.on_request_will_be_sent),
                     ("Network.requestWillBeSentExtraInfo", self.on_request_extra_info),
                     ("Network.responseReceived", self.on_response_received),
                     ("Network.responseReceivedExtraInfo", self.on_response_received_extra_info),
                     ("Page.frameNavigated", self.on_frame_navigated)):
            try:
                s.remove_listener(n, c)
            except Exception:
                pass
        for cmd in ["Network.disable", "Page.disable", "detach"]:
            try:
                await s.send(cmd)
            except Exception:
                pass

    def on_request_will_be_sent(self, e: dict) -> None:
        rid = e.get("requestId", "")
        self.correlator.on_request_will_be_sent(e)
        if rid:
            self._maybe_emit(rid)

    def on_request_extra_info(self, e: dict) -> None:
        self.correlator.on_request_extra_info(e)
        if rid := e.get("requestId"):
            self._maybe_emit(rid)

    def on_response_received(self, e: dict) -> None:
        meta = self.correlator.on_response_received(e)
        if meta:
            self._maybe_emit(e.get("requestId", ""), meta=meta)

    def on_response_received_extra_info(self, e: dict) -> None:
        meta = self.correlator.on_response_received_extra_info(e)
        if meta:
            self._maybe_emit(e.get("requestId", ""), meta=meta)

    def on_frame_navigated(self, e: dict) -> None:
        self.correlator.on_frame_navigated(e)

    def _maybe_emit(self, rid: str, meta: dict | None = None) -> None:
        if meta is None:
            meta = self.correlator.build_meta(rid)
        if not meta or not meta.get("url") or not (200 <= meta.get("status", 0) < 300):
            return
        prev = self._emitted.get(rid)
        if not prev or prev != meta:
            self._emitted[rid] = dict(meta)
            if self._on_meta:
                self._on_meta(meta)

    def forget(self, rid: str) -> None:
        self.correlator.forget(rid)
        self._emitted.pop(rid, None)
