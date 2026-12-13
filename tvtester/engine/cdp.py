"""Observare CDP a traficului de pe pagina Chrome existentă."""

from __future__ import annotations
from typing import Any, Callable
from .candidates import _clean, mask_url

def _header_ci(headers: Any, key: str) -> str:
    if not headers or not isinstance(headers, dict): return ""
    for k, v in headers.items():
        if str(k).lower() == key.lower(): return str(v)
    return ""

def _initiator_url_as_string(raw: Any) -> str:
    """Extract issuer URL from initiator structure."""
    if isinstance(raw, dict):
        return raw.get("url", "") or raw.get("origin", "")
    if isinstance(raw, str):
        return raw
    return ""

class CdpCorrelator:
    def __init__(self, max_requests: int = 500) -> None:
        self.max_requests = max_requests
        self.requests: dict[str, dict[str, Any]] = {}
        self.responses: dict[str, dict[str, Any]] = {}
        self._frames: dict[str, str] = {}

    def on_request_will_be_sent(self, event: dict[str, Any]) -> None:
        req_id = event.get("requestId", "")
        if not req_id: return
        request = event.get("request") or {}
        url = _clean(request.get("url") or "")
        method = _clean(request.get("method") or "GET")
        req_headers = request.get("headers") or {}
        referer = _clean(_header_ci(req_headers, "referer"))
        ct = _clean(_header_ci(req_headers, "content-type"))
        init = _initiator_url_as_string(event.get("initiator"))

        redirect_resp = event.get("redirectResponse")
        if redirect_resp:
            # Salvăm redirect-ul într-un răspuns cu status non-redirecționat
            self.responses[req_id] = {
                "url": _clean(redirect_resp.get("url", "")),
                "status": int(redirect_resp.get("status") or 302),
                "content_type": _clean(_header_ci(redirect_resp.get("headers"), "content-type")),
                "frame_id": event.get("frameId", ""),
                "frame_url": self._resolve_frame_url(event.get("frameId", "")),
                "is_redirect": True
            }

            # Începem o stare nouă pentru cererea următoare
            self.requests[req_id] = {
                "url": url, "method": method, "referer": "", "content_type": "",
                "initiator_url": init, "resource_type": _clean(event.get("type", "")),
                "redirected_from": _clean(redirect_resp.get("url", ""))
            }
            return

        # Cerere normală - nu transferăm Referer, Content-Type sau alte metadate
        prev = self.requests.get(req_id)
        if prev:
            entry = prev.copy()
            entry["url"] = url
            entry["method"] = method
            entry["initiator_url"] = init
            entry["resource_type"] = _clean(event.get("type", ""))
            entry["redirected_from"] = ""
        else:
            entry = {
                "url": url, "method": method, "referer": referer, "content_type": ct,
                "initiator_url": init, "resource_type": _clean(event.get("type", "")),
                "redirected_from": ""
            }
            if not entry.get("url"): entry["url"] = url
            if referer and not entry.get("referer"): entry["referer"] = referer
            if ct and not entry.get("content_type"): entry["content_type"] = ct
        self.requests[req_id] = entry
        self._evict()

    def on_request_extra_info(self, event: dict[str, Any]) -> None:
        req_id = event.get("requestId", "")
        if not req_id: return
        h = event.get("headers") or {}
        ref = _clean(_header_ci(h, "referer"))
        ct = _clean(_header_ci(h, "content-type"))

        # Verificăm dacă acest ExtraInfo are legătură cu un redirect
        redirect_resp = event.get("redirectResponse")
        if redirect_resp:
            redirect_url = _clean(redirect_resp.get("url", ""))
            redirect_status = int(redirect_resp.get("status") or 302)

            ref_to_use = ref if ref else ""
            ct_to_use = ct if ct else ""

            self.responses[req_id] = {
                "url": redirect_url,
                "status": redirect_status,
                "content_type": ct_to_use,
                "frame_id": event.get("frameId", ""),
                "frame_url": self._resolve_frame_url(event.get("frameId", "")),
                "is_redirect": True
            }
            self.requests[req_id] = {
                "url": "", "method": "GET", "referer": ref_to_use,
                "content_type": ct_to_use, "initiator_url": "", "resource_type": "",
                "redirected_from": redirect_url
            }
            return

        # ExtraInfo pentru cerere normală sau redirect ambiguu
        if req_id not in self.requests:
            self.requests[req_id] = {"url": "", "method": "GET", "referer": ref, "content_type": ct,
                                     "initiator_url": "", "resource_type": "", "redirected_from": ""}
        else:
            e = self.requests[req_id]
            # Actualizăm doar dacă există și e sigură asocierea
            if ref and (e.get("referer") == "" or e.get("redirected_from")):
                e["referer"] = ref
            if ct and (e.get("content_type") == "" or e.get("redirected_from")):
                e["content_type"] = ct

    def on_response_received(self, event: dict[str, Any]) -> dict[str, Any] | None:
        resp = event.get("response") or {}
        req_id = event.get("requestId", "")
        url = _clean(resp.get("url") or "")
        if not url: return None
        status = int(resp.get("status") or 0)
        h = resp.get("headers") or {}
        ct = _clean(_header_ci(h, "content-type")) or _clean(resp.get("mime", ""))

        # Păstrăm URL-ul, status-ul și Content-Type de la răspuns
        # Metadatele precum Referer nu sunt transferate automat
        self.responses[req_id] = {
            "url": url, "status": status, "content_type": ct, "is_redirect": False,
            "frame_id": event.get("frameId", ""),
            "frame_url": self._resolve_frame_url(event.get("frameId", ""))
        }
        return self.build_meta(req_id)

    def on_response_received_extra_info(self, event: dict[str, Any]) -> dict[str, Any] | None:
        req_id = event.get("requestId", "")
        has_extra_info = event.get("hasExtraInfo", True)

        if not has_extra_info:
            return None

        # Pentru cerere normală sau redirect clar asociat
        if req_id in self.responses and not self.responses[req_id].get("is_redirect"):
            h = event.get("headers") or {}
            ct = _clean(_header_ci(h, "content-type"))
            if ct:
                self.responses[req_id]["content_type"] = ct

            s = event.get("statusCode")
            if s:
                self.responses[req_id]["status"] = int(s)

            return self.build_meta(req_id)

        # Redirect cu extra info - reacționați conform redirectHasExtraInfo
        redirect_has_extra = event.get("redirectHasExtraInfo")
        if redirect_has_extra is True:
            # Metadate sigure asociate - folosiți-le
            h = event.get("headers") or {}
            ct = _clean(_header_ci(h, "content-type"))
            if ct:
                self.responses[req_id]["content_type"] = ct
            return self.build_meta(req_id)

        # Redirect ambiguu sau fără extra info - ignorăm
        return None

    def build_meta(self, req_id: str) -> dict[str, Any] | None:
        req = self.requests.get(req_id)
        resp = self.responses.get(req_id)
        if not req or not resp or resp.get("is_redirect") or not resp.get("url"): return None
        return {
            "url": resp["url"], "referer": req.get("referer", ""), "method": req.get("method", "GET"),
            "status": resp["status"], "content_type": resp.get("content_type") or req.get("content_type", ""),
            "resource_type": (req.get("resource_type", "") or resp.get("resource_type", "unknown")).lower(),
            "frame_url": resp.get("frame_url") or self._resolve_frame_url(resp.get("frame_id", "")),
            "initiator_url": req.get("initiator_url", "")
        }

    def set_frames(self, frames: list[dict[str, str]]) -> None:
        for f in frames or []:
            if fid := f.get("frameId"): self._frames[fid] = _clean(f.get("url", ""))

    def on_frame_navigated(self, event: dict[str, Any]) -> None:
        f = event.get("frame") or {}
        if fid := f.get("id"): self._frames[fid] = _clean(event.get("frame", {}).get("url", ""))

    def _resolve_frame_url(self, fid: str) -> str: return self._frames.get(fid, "")
    def forget(self, rid: str) -> None:
        self.requests.pop(rid, None)
        self.responses.pop(rid, None)
    def _evict(self) -> None:
        while len(self.requests) > self.max_requests:
            self.forget(next(iter(self.requests)))

class CdpObserver:
    def __init__(self, corr: CdpCorrelator | None = None) -> None:
        self.correlator = corr or CdpCorrelator()
        self._session: Any = None
        self._on_meta: Callable[[dict[str, Any]], None] | None = None
        self._emitted: dict[str, dict[str, Any]] = {}

    def set_on_meta(self, cb: Callable[[dict[str, Any]], None] | None) -> None:
        self._on_meta = cb

    async def attach(self, ctx, page) -> bool:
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
        if not s: return

        for n, c in (("Network.requestWillBeSent", self.on_request_will_be_sent),
                     ("Network.requestWillBeSentExtraInfo", self.on_request_extra_info),
                     ("Network.responseReceived", self.on_response_received),
                     ("Network.responseReceivedExtraInfo", self.on_response_received_extra_info),
                     ("Page.frameNavigated", self.on_frame_navigated)):
            try: s.remove_listener(n, c)
            except Exception: pass

        try:
            await s.send("Network.disable")
        except Exception:
            pass

        try:
            await s.send("Page.disable")
        except Exception:
            pass

        try:
            await s.detach()
        except Exception:
            pass

    def on_request_will_be_sent(self, e: dict) -> None:
        self.correlator.on_request_will_be_sent(e)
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
        if meta is None: meta = self.correlator.build_meta(rid)
        if not meta or not meta.get("url") or not (200 <= meta.get("status", 0) < 300):
            return

        if rid not in self._emitted:
            # Prima emisie completă
            self._emitted[rid] = dict(meta)
            if self._on_meta: self._on_meta(meta)
        else:
            # Verificăm dacă sunt complet diferite
            prev = self._emitted[rid]
            if (prev.get("url") == meta.get("url") and
                prev.get("status") == meta.get("status") and
                prev.get("content_type") == meta.get("content_type")):
                return  # Identical - nu reemitem

            self._emitted[rid] = dict(meta)
            if self._on_meta: self._on_meta(meta)

    def forget(self, rid: str) -> None:
        self.correlator.forget(rid)
        self._emitted.pop(rid, None)
