"""Observare CDP a traficului de pe pagina Chrome existentă.

Asocierea demonstrabilă `ExtraInfo` pe hop (conform protocolului oficial CDP
Network). Un `requestWillBeSent` = un *hop*; redirect-urile reutilizează
același `requestId`, deci fiecare eveniment e un hop separat, ordonat după
apariție. Nu inventăm identificatori de generație și nu presupunem o ordine
fixă a evenimentelor `*ExtraInfo` față de evenimentele principale.
"""

from __future__ import annotations
from typing import Any, Callable
from .candidates import _clean, mask_url

def _header_ci(headers: Any, key: str) -> str:
    if not headers or not isinstance(headers, dict): return ""
    for k, v in headers.items():
        if str(k).lower() == key.lower(): return str(v)
    return ""

def _initiator_url_as_string(raw: Any) -> str:
    if isinstance(raw, dict):
        return raw.get("url") or raw.get("origin") or ""
    return _clean(str(raw)) if isinstance(raw, str) else ""

def _empty_response(frame_id: str, frame_url: str) -> dict[str, Any]:
    return {"url": "", "status": 0, "content_type": "",
            "frame_id": frame_id, "frame_url": frame_url, "is_redirect": False}

class CdpCorrelator:
    """Corelează evenimentele CDP în hopuri per `requestId` și aplică `ExtraInfo`
    demonstrabil (pas 23E).

    Modelul de memorie:
      - Fiecare hop are propriul slot `request`, creat o singură dată.
      - `redirectResponse` aparține HOPULUI ANTERIOR.
      - `redirectHasExtraInfo=True` semnalează că noul hop așteaptă ExtraInfo;
        păstrează de asemenea sloturile hopului anterior deschise pentru evenimente
        întârziate, înregistrate în cozi separate.
      - `redirectHasExtraInfo=False` sau indicatorul absent închide sloturile
        anterior și curăță așteptările/pending-ul hopului respectiv.
      - `hasExtraInfo` din `responseReceived` (sau redirectResponse) guvernează
        dacă răspunsul poate primi `responseReceivedExtraInfo`.
      - Evacuarea respectă o politică deterministă: elimină intrările cele mai
        vechi (FIFO) dintr-o listă globală de urmărire a tuturor structurilor
        de tip pending/așteptare.
    """

    def __init__(self, max_requests: int = 500, max_pending_per_rid: int = 20, max_global_pending: int = 2000) -> None:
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
        # Urmărirea ordinii globale pentru evacuare FIFO reală.
        self._global_order: list[tuple[str, str, Any]] = []

    # ---------------------------------------------------------------- helpers

    def _last_hop(self, rid: str) -> int:
        return len(self._hops.get(rid, [])) - 1

    def _get_eligible_slots(self, rid: str, kind: str, hop: int | None = None) -> list[dict[str, Any]]:
        """Returnează toate sloturile eligibile (deschise și fără eveniment) pentru un hop."""
        return [s for s in self._slots.get(rid, [])
                if s["kind"] == kind and s["event"] is None and not s["closed"]
                and (hop is None or s["hop"] == hop)]

    def _sync_current_state(self, rid: str) -> None:
        hops = self._hops.get(rid, [])
        if not hops: return
        last = hops[-1]
        self.requests[rid] = dict(last["request"])
        self.responses[rid] = dict(last["response"])

    def _apply_request_extra(self, rid: str, hop: int, event: dict[str, Any]) -> None:
        hops = self._hops.get(rid, [])
        if not (0 <= hop < len(hops)): return
        target = hops[hop]["request"]
        ref = _clean(_header_ci(event.get("headers") or {}, "referer"))
        if ref: target["referer"] = ref

    def _apply_response_extra_fields(self, rid: str, hop: int, event: dict[str, Any]) -> None:
        hops = self._hops.get(rid, [])
        if not (0 <= hop < len(hops)): return
        target = hops[hop]["response"]
        h = event.get("headers") or {}
        ct = _clean(_header_ci(h, "content-type"))
        if ct: target["content_type"] = ct
        s = event.get("statusCode")
        if s: target["status"] = int(s)

    def _consume_pending(self, rid: str, kind: str, hop: int) -> None:
        """Consumă `pending`-ul de tip `kind` pentru hopul `hop` dacă este unic eligibil."""
        pend = self._pending_extra.get(rid, [])
        if not pend: return
        remaining: list[dict[str, Any]] = []
        changed = False
        for p in pend:
            if p.get("kind") == kind:
                # Dacă `hop` este -1, acceptăm orice hop (pentru asociere înainte de hop).
                target_hop = p.get("hop")
                if hop == -1 or target_hop == hop:
                    if self._safe_associate(rid, kind, p["event"], target_hop):
                        self._remove_from_global_order(rid, "pending", p)
                        changed = True
                        continue
            remaining.append(p)
        if changed:
            self._pending_extra[rid] = remaining
            if not remaining: self._pending_extra.pop(rid, None)

    def _safe_associate(self, rid: str, kind: str, event: dict[str, Any], hop: int) -> bool:
        """Asociază evenimentul cu un hop doar dacă este eligibil."""
        eligible = [s for s in self._slots.get(rid, [])
                    if s["kind"] == kind and s["hop"] == hop
                    and s["event"] is None and not s["closed"]]
        if len(eligible) == 1:
            target = eligible[0]
            target["event"] = event
            if kind == "request": self._apply_request_extra(rid, hop, event)
            else: self._apply_response_extra_fields(rid, hop, event)
            if hop == self._last_hop(rid): self._sync_current_state(rid)
            return True
        return False

    def _add_pending(self, rid: str, kind: str, hop: int, event: dict[str, Any]) -> None:
        """Adaugă în pending și aplică limitele."""
        item = {"kind": kind, "hop": hop, "event": event}
        self._pending_extra.setdefault(rid, []).append(item)
        self._global_order.append((rid, "pending", item))
        self._enforce_per_rid_limit(rid)
        self._enforce_global_limit()

    def _add_to_queue(self, rid: str, structure: str, hop: int) -> None:
        if structure == "request":
            self._extra_request_queue.setdefault(rid, []).append(hop)
        else:
            self._extra_response_queue.setdefault(rid, []).append(hop)
        self._global_order.append((rid, structure, hop))
        self._enforce_per_rid_limit(rid)
        self._enforce_global_limit()

    def _remove_from_global_order(self, rid: str, struct: str, data: Any) -> None:
        try:
            self._global_order.remove((rid, struct, data))
        except ValueError:
            pass

    def _enforce_per_rid_limit(self, rid: str) -> None:
        """Limitează totalul pentru un RID eliminând cele mai vechi intrări din global_order."""
        rid_total = (len(self._pending_extra.get(rid, [])) +
                     len(self._extra_request_queue.get(rid, [])) +
                     len(self._extra_response_queue.get(rid, [])))
        if rid_total <= self.max_pending_per_rid: return

        to_remove = rid_total - self.max_pending_per_rid
        idx = 0
        while to_remove > 0 and idx < len(self._global_order):
            entry = self._global_order[idx]
            if entry[0] == rid:
                self._delete_entry(entry[0], entry[1], entry[2])
                self._global_order.pop(idx)
                to_remove -= 1
            else:
                idx += 1

    def _enforce_global_limit(self) -> None:
        """Menține totalul sub max_global_pending prin eliminare deterministă FIFO."""
        while len(self._global_order) > self.max_global_pending:
            rid, struct, data = self._global_order.pop(0)
            self._delete_entry(rid, struct, data)

    def _delete_entry(self, rid: str, struct: str, data: Any) -> None:
        """Șterge efectiv o intrare din structura sa internă."""
        if struct == "pending":
            if rid in self._pending_extra:
                lst = self._pending_extra[rid]
                if data in lst:
                    lst.remove(data)
                    if not lst: self._pending_extra.pop(rid)
        elif struct == "request":
            if rid in self._extra_request_queue:
                lst = self._extra_request_queue[rid]
                if data in lst:
                    lst.remove(data)
                    if not lst: self._extra_request_queue.pop(rid)
        elif struct == "response":
            if rid in self._extra_response_queue:
                lst = self._extra_response_queue[rid]
                if data in lst:
                    lst.remove(data)
                    if not lst: self._extra_response_queue.pop(rid)

    # ---------------------------------------------------------------- events

    def on_request_will_be_sent(self, event: dict[str, Any]) -> None:
        rid = event.get("requestId", "")
        if not rid: return
        request = event.get("request") or {}
        url = _clean(request.get("url") or "")
        method = _clean(request.get("method") or "GET")
        referer = _clean(_header_ci(request.get("headers") or {}, "referer"))
        init = _initiator_url_as_string(event.get("initiator"))
        resource_type = _clean(event.get("type") or "unknown")
        frame_id = event.get("frameId", "")
        frame_url = self._resolve_frame_url(frame_id)
        redir_resp = event.get("redirectResponse")
        is_redir = bool(redir_resp)
        hops = self._hops.setdefault(rid, [])
        prev_index = len(hops) - 1

        new_index = len(hops)
        # 1. Creăm hopul înainte de a asocia referer-ul, ca să avem unde pune
        hops.append({"request": {}, "response": _empty_response(frame_id, frame_url)})
        
        self.requests[rid] = {
            "url": url, "method": method, "referer": referer,
            "initiator_url": init or (self.requests.get(rid) or {}).get("initiator_url", ""),
            "resource_type": resource_type,
        }
        hops[new_index]["request"] = dict(self.requests[rid])
        
        # 2. Slotul trebuie creat ÎNAINTE de consumul de pending
        slots = self._slots.setdefault(rid, [])
        slots.append({"kind": "request", "hop": new_index, "event": None, "closed": False})

        if is_redir:
            redir_url = _clean(redir_resp.get("url", ""))
            redir_status = int(redir_resp.get("status") or 302)
            redir_dict = {"url": redir_url, "status": redir_status, "content_type": "",
                          "frame_id": frame_id, "frame_url": frame_url, "is_redirect": True}
            if prev_index >= 0:
                hops[prev_index]["response"] = dict(redir_dict)

            rhei = event.get("redirectHasExtraInfo")
            if prev_index >= 0:
                if rhei is True or (redir_resp and redir_resp.get("hasExtraInfo")):
                    # Request waiter: doar dacă nu are deja eveniment.
                    req_slots = [s for s in slots if s["kind"] == "request" and s["hop"] == prev_index]
                    if req_slots and req_slots[0]["event"] is None:
                        if prev_index not in self._extra_request_queue.get(rid, []):
                            self._add_to_queue(rid, "request", prev_index)

                    # Response waiter
                    existing_resp = [s for s in slots if s["kind"] == "response" and s["hop"] == prev_index]
                    if not existing_resp:
                        slots.append({"kind": "response", "hop": prev_index, "event": None, "closed": False})
                        self._add_to_queue(rid, "response", prev_index)
                    elif existing_resp[0]["event"] is None and not existing_resp[0]["closed"]:
                        if prev_index not in self._extra_response_queue.get(rid, []):
                            self._add_to_queue(rid, "response", prev_index)

                    self._consume_pending(rid, "response", prev_index)
                else:
                    self._clear_hop_expectations(rid, prev_index)
                    for s in slots:
                        if s["hop"] == prev_index: s["closed"] = True

            self._consume_pending(rid, "request", new_index)
            self._sync_current_state(rid)
            self.responses[rid] = dict(redir_dict)
        else:
            self.responses[rid] = dict(hops[new_index]["response"])
            self._consume_pending(rid, "request", new_index)
            self._sync_current_state(rid)
        self._evict()

    def _clear_hop_expectations(self, rid: str, hop: int) -> None:
        """Elimină așteptările (cozi și pending) pentru un hop specific."""
        for struct, dict_attr in [("request", self._extra_request_queue), ("response", self._extra_response_queue)]:
            lst = dict_attr.get(rid, [])
            if hop in lst:
                while hop in lst: lst.remove(hop)
                self._global_order = [e for e in self._global_order if not (e[0] == rid and e[1] == struct and e[2] == hop)]
            if not lst: dict_attr.pop(rid, None)

        if rid in self._pending_extra:
            pends = self._pending_extra[rid]
            new_pends = []
            for p in pends:
                if p["hop"] == hop:
                    self._remove_from_global_order(rid, "pending", p)
                else:
                    new_pends.append(p)
            self._pending_extra[rid] = new_pends
            if not new_pends: self._pending_extra.pop(rid)

    def on_request_extra_info(self, event: dict[str, Any]) -> None:
        rid = event.get("requestId", "")
        if not rid: return

        # 1. Asociere prin coadă
        queue = self._extra_request_queue.get(rid, [])
        if queue:
            target_hop = queue.pop(0)
            self._remove_from_global_order(rid, "request", target_hop)
            if self._safe_associate(rid, "request", event, target_hop):
                return
        else:
            # Încercăm asocierea cu pending-ul existent pentru orice hop, dacă hop-ul curent nu e definit
            self._consume_pending(rid, "request", -1) # -1 pentru orice hop

        # 2. Asociere generică: doar dacă există EXACT UN slot eligibil
        eligible = self._get_eligible_slots(rid, "request")
        if len(eligible) == 1:
            target = eligible[0]
            if self._safe_associate(rid, "request", event, target["hop"]):
                return

        # 3. Altfel -> pending
        hop = self._last_hop(rid)
        if hop < 0: hop = 0
        self._add_pending(rid, "request", hop, event)

    def on_response_received(self, event: dict[str, Any]) -> dict[str, Any] | None:
        rid = event.get("requestId", "")
        resp_payload = event.get("response") or {}
        url = _clean(resp_payload.get("url") or "")
        if not url or not rid:
            return None
        status = int(resp_payload.get("status") or 0)
        h = resp_payload.get("headers") or {}
        ct = _clean(_header_ci(h, "content-type")) or _clean(resp_payload.get("mime", ""))
        frame_id = event.get("frameId", "")
        resp_dict = {"url": url, "status": status, "content_type": ct, "is_redirect": False,
                     "frame_id": frame_id, "frame_url": self._resolve_frame_url(frame_id)}
        hops = self._hops.get(rid, [])
        cur = len(hops) - 1
        if cur >= 0:
            hops[cur]["response"] = dict(resp_dict)
            has_extra = event.get("hasExtraInfo")
            slot_closed = has_extra is False

            existing = [s for s in self._slots.get(rid, []) if s["kind"] == "response" and s["hop"] == cur]
            if not existing:
                self._slots.setdefault(rid, []).append(
                    {"kind": "response", "hop": cur, "event": None, "closed": slot_closed}
                )
            else:
                existing[0]["closed"] = slot_closed

            if slot_closed:
                self._clear_hop_expectations(rid, cur)
            else:
                self._consume_pending(rid, "response", cur)
        self._sync_current_state(rid)
        return self.build_meta(rid)

    def on_response_received_extra_info(self, event: dict[str, Any]) -> dict[str, Any] | None:
        rid = event.get("requestId", "")
        if not rid: return None

        queue = self._extra_response_queue.get(rid, [])
        if queue:
            target_hop = queue.pop(0)
            self._remove_from_global_order(rid, "response", target_hop)
            if self._safe_associate(rid, "response", event, target_hop):
                return self.build_meta(rid)

        eligible = self._get_eligible_slots(rid, "response")
        if len(eligible) == 1:
            target = eligible[0]
            if self._safe_associate(rid, "response", event, target["hop"]):
                return self.build_meta(rid)

        hop = self._last_hop(rid)
        if hop < 0: hop = 0
        self._add_pending(rid, "response", hop, event)
        return self.build_meta(rid)

    def build_meta(self, rid: str) -> dict[str, Any] | None:
        req = self.requests.get(rid)
        resp = self.responses.get(rid)
        if not req or not resp or resp.get("is_redirect") or not resp.get("url"): return None
        return {
            "url": resp["url"], "referer": req.get("referer", ""), "method": req.get("method", "GET"),
            "status": resp["status"], "content_type": resp.get("content_type", ""),
            "resource_type": req.get("resource_type", "unknown").lower(),
            "frame_url": resp.get("frame_url") or self._resolve_frame_url(resp.get("frame_id", "")),
            "initiator_url": req.get("initiator_url", "")
        }

    def set_frames(self, frames: list[dict[str, str]]) -> None:
        for f in frames or []:
            if fid := f.get("frameId"): self._frames[fid] = _clean(f.get("url", ""))

    def on_frame_navigated(self, event: dict[str, Any]) -> None:
        f = event.get("frame") or {}
        if fid := f.get("id"): self._frames[fid] = _clean(f.get("url", ""))

    def _resolve_frame_url(self, fid: str) -> str: return self._frames.get(fid, "")

    def forget(self, rid: str) -> None:
        for d in [self.requests, self.responses, self._hops, self._slots, self._pending_extra, self._extra_request_queue, self._extra_response_queue]:
            d.pop(rid, None)
        self._global_order = [e for e in self._global_order if e[0] != rid]

    def _evict(self) -> None:
        orphan_rids = (set(self._pending_extra.keys()) | set(self._extra_request_queue.keys()) | set(self._extra_response_queue.keys())) - set(self.requests.keys())
        for rid in orphan_rids: self.forget(rid)
        while len(self.requests) > self.max_requests:
            rid = next(iter(self.requests))
            self.forget(rid)

class CdpObserver:
    def __init__(self, corr: CdpCorrelator | None = None) -> None:
        self.correlator = corr or CdpCorrelator()
        self._session: Any = None
        self._on_meta: Callable[[dict[str, Any]], None] | None = None
        self._emitted: dict[str, dict[str, Any]] = {}
    @property
    def session(self) -> Any: return self._session
    def set_on_meta(self, cb: Callable[[dict[str, Any]], None] | None) -> None: self._on_meta = cb
    async def attach(self, ctx: Any, page: Any) -> bool:
        try:
            self._session = await ctx.new_cdp_session(page)
            self._session.on("Network.requestWillBeSent", self.on_request_will_be_sent)
            self._session.on("Network.requestWillBeSentExtraInfo", self.on_request_extra_info)
            self._session.on("Network.responseReceived", self.on_response_received)
            self._session.on("Network.responseReceivedExtraInfo", self.on_response_received_extra_info)
            self._session.on("Page.frameNavigated", self.on_frame_navigated)
            await self._session.send("Network.enable")
            try: await self._session.send("Page.enable")
            except Exception: pass
            return True
        except Exception: await self.detach(); return False
    async def detach(self) -> None:
        s = self._session; self._session = None
        if not s: return
        for n, c in (("Network.requestWillBeSent", self.on_request_will_be_sent),
                     ("Network.requestWillBeSentExtraInfo", self.on_request_extra_info),
                     ("Network.responseReceived", self.on_response_received),
                     ("Network.responseReceivedExtraInfo", self.on_response_received_extra_info),
                     ("Page.frameNavigated", self.on_frame_navigated)):
            try: s.remove_listener(n, c)
            except Exception: pass
        for cmd in ["Network.disable", "Page.disable", "detach"]:
            try: await s.send(cmd)
            except Exception: pass
    def on_request_will_be_sent(self, e: dict) -> None:
        rid = e.get("requestId", "")
        self.correlator.on_request_will_be_sent(e)
        if rid: self._maybe_emit(rid)
    def on_request_extra_info(self, e: dict) -> None:
        self.correlator.on_request_extra_info(e)
        if rid := e.get("requestId"): self._maybe_emit(rid)
    def on_response_received(self, e: dict) -> None:
        meta = self.correlator.on_response_received(e)
        if meta: self._maybe_emit(e.get("requestId", ""), meta=meta)
    def on_response_received_extra_info(self, e: dict) -> None:
        meta = self.correlator.on_response_received_extra_info(e)
        if meta: self._maybe_emit(e.get("requestId", ""), meta=meta)
    def on_frame_navigated(self, e: dict) -> None: self.correlator.on_frame_navigated(e)
    def _maybe_emit(self, rid: str, meta: dict | None = None) -> None:
        if meta is None: meta = self.correlator.build_meta(rid)
        if not meta or not meta.get("url") or not (200 <= meta.get("status", 0) < 300): return
        prev = self._emitted.get(rid)
        if not prev or prev != meta:
            self._emitted[rid] = dict(meta)
            if self._on_meta: self._on_meta(meta)
    def forget(self, rid: str) -> None:
        self.correlator.forget(rid); self._emitted.pop(rid, None)
