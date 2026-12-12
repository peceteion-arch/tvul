"""Observare CDP a traficului de pe pagina Chrome existentă (fără al doilea browser).

Playwright expune CDP prin `context.new_cdp_session(page)`. Aici subscrivorii la
`Network.requestWillBeSent`, `Network.requestWillBeSentExtraInfo`,
`Network.responseReceived` și `Network.loadingFailed` pentru a extrage
metadate pe care Playwright le pierd: initiator URL, tipul exact de resource
(`type` la top-level la `responseReceived`), status, content-type și frame
în care s-a cerut.

Design:
- `CdpCorrelator`: starea și logica de corelare request↔response↔initiator.
  Funcții puri, testabile fără browser.
- `CdpObserver`: subscrivant la evenimente CDP, invocă un callback pe fiecare
  eveniment de response (cu payload curățat). Nu emite direct la UI.

NU descarcă corpuri, NU salvează cookie/Authorization, NU decide dacă un
răspuns e stream (decizia rămâne la `CandidateCollector` / pasul FFprobe).
"""

from __future__ import annotations

import os
from typing import Any, Callable

from .candidates import _clean, mask_url


def _header_ci(headers: Any, key: str) -> str:
    """Caută un header *case-insensitiv* (CDP trimite headeri cu chei mixe).

    `Referer`, `referer`, `REFERER` => aceeași valoare. `Cookie`,
    `Set-Cookie` și `Authorization` nu trebuie să ajung la log (pasul 2,
    cerința E).
    """
    if not headers or not isinstance(headers, dict):
        return ""
    for k, v in headers.items():
        if str(k).lower() == key.lower():
            return str(v)
    return ""


class CdpCorrelator:
    """Corelează request/response/redirect/initiator din evenimente CDP reale.

    `requests[requestId]` ține metoda, URL-ul, initiator-ul și (după
    `requestWillBeSentExtraInfo`) headerii relevanți (Referer, Content-Type).
    La un redirect, CDP emite iar `requestWillBeSent` cu același `requestId`
    și URL-ul nou; păstrăm initiator-ul *inițial* și URL-ul *dinaintea*
    redirect-ului (cerința 5 din pas3).
    """

    def __init__(self, max_requests: int = 500) -> None:
        self.max_requests = max_requests
        self.requests: dict[str, dict[str, Any]] = {}
        self.redirects: dict[str, dict[str, Any]] = {}
        self._frames: dict[str, str] = {}

    # --- Evenimente Network (structuri reale CDP) -----------

    def on_request_will_be_sent(self, event: dict[str, Any]) -> None:
        """`Network.requestWillBeSent`.

        Structură reală:
          `requestId`, `loaderId`, `documentURL`,
          `request`: {`url`, `method`, `headers`, ...},
          `type` (resourceType la nivel de eveniment, ex. "XHR", "Script", ...),
          `initiator` (dict cu `type` și `url`/`origin`)
        """
        req_id = event.get("requestId", "")
        if not req_id:
            return

        request = event.get("request") or {}
        url = _clean(request.get("url") or "")
        method = _clean(request.get("method") or "GET")
        req_headers = request.get("headers") or {}
        content_type = _clean(_header_ci(req_headers, "content-type"))
        referer = _clean(_header_ci(req_headers, "referer"))

        initiator_url = _clean(self._initiator_url(event.get("initiator")))

        entry = {
            "url": url,
            "method": method,
            "content_type": content_type,
            "referer": referer,
            "initiator_url": initiator_url,
            "resource_type": _clean(event.get("type", "")),
            "redirected_from": "",
        }

        # La redirect, CDP re-emite `requestWillBeSent` cu același `requestId`
        # și URL-ul nou. Păstrăm initiator-ul și URL-ul inițial (cerința 5).
        if req_id in self.requests:
            prev = self.requests[req_id]
            if prev.get("initiator_url"):
                entry["initiator_url"] = prev["initiator_url"]
            elif initiator_url:
                entry["initiator_url"] = initiator_url
            entry["redirected_from"] = prev.get("url", "")
            # URL-ul e noul (redirect); păstrăm doar ca referință la
            # `redirected_from`. `method`/`referer`/`content_type` pot fi
            # rescrise de noua cerere — e corect (redirect-ul schimbă contextul).
            if prev.get("referer") and not entry["referer"]:
                entry["referer"] = prev["referer"]
            if prev.get("method") and not entry["method"]:
                entry["method"] = prev["method"]

        self.requests[req_id] = entry
        self._evict()

    def on_request_extra_info(self, event: dict[str, Any]) -> None:
        """`Network.requestWillBeSentExtraInfo`.

        Structură reală:
          `requestId`,
          `headers` (headerii de request — case-mixed),
          `cookieHeader` (se ignoră — pasul 2, cerința E),
          `initiator` (dict sau lipsă)
        NU conține `url` / `method` / `request` — doar *suplimentează*
        `requestWillBeSent` care a venit deja. Nu suprascrie nimic dacă
        cererea nu e cunoscută încă.
        """
        req_id = event.get("requestId", "")
        if not req_id:
            return

        extra_headers = event.get("headers") or {}
        extra_referer = _clean(_header_ci(extra_headers, "referer"))
        extra_content_type = _clean(_header_ci(extra_headers, "content-type"))
        extra_initiator = _clean(self._initiator_url(event.get("initiator")))

        entry = self.requests.get(req_id)
        if entry is None:
            # CDP a trimis ExtraInfo înainte de requestWillBeSent (rare,
            # dar posibil); păstrăm ce știm și îl completăm la requestWillBeSent.
            entry = {
                "url": "", "method": "", "content_type": "",
                "referer": "", "initiator_url": "", "resource_type": "",
                "redirected_from": "",
            }
            self.requests[req_id] = entry
            self._evict()

        # Fără suprascriere: ExtraInfo completează *doar* ce nu e deja cunoscut.
        if extra_referer and not entry.get("referer"):
            entry["referer"] = extra_referer
        if extra_content_type and not entry.get("content_type"):
            entry["content_type"] = extra_content_type
        if extra_initiator and not entry.get("initiator_url"):
            entry["initiator_url"] = extra_initiator

    def on_response_received(self, event: dict[str, Any]) -> dict[str, Any] | None:
        """`Network.responseReceived` — structura REALĂ:
        - `requestId`
        - `type` (la top-level, ex. "XHR", "Document", "Script", "Media")
        - `frameId`, `loaderId`, `processId`, `timestamp`
        - `response`: {`url`, `status`, `statusText`, `headers`, `mime`, ...}
        """
        resp = event.get("response") or {}
        req_id = event.get("requestId", "")

        url = _clean(resp.get("url") or "")
        if not url:
            return None

        status = int(resp.get("status") or 0)
        resp_headers = resp.get("headers") or {}
        content_type = _clean(resp_headers.get("content-type", "")) or _clean(
            resp.get("mime", "")
        )
        # `type` e la top-level la evenimentul real — nu sub `params`.
        resource_type = _clean(event.get("type", ""))

        req_info = self.requests.get(req_id, {})
        referrer = _clean(req_info.get("referer", "")) or _clean(
            _header_ci(resp_headers, "referer")
        )

        initiator_url = _clean(req_info.get("initiator_url", ""))

        return {
            "url": url,
            "referer": referrer,
            "method": req_info.get("method", "GET") or "GET",
            "status": status,
            "content_type": content_type,
            "resource_type": (resource_type or "unknown").lower(),
            "frame_url": self._resolve_frame_url(event.get("frameId", "")),
            "initiator_url": initiator_url,
        }

    # --- Frames: asociere `frameId` ↔ URL ------------------

    def set_frames(self, frames: list[dict[str, str]]) -> None:
        """Înregistrează URL-urile frame-urilor curente (din `page.frames`).

        `frames` e o listă de `{"frameId": "f1", "url": "https://embed/..."}`.
        `CdpObserver.attach()` o cheamă o dată la atașare; `Capture` poate
        re-cheam-o la navigări.
        """
        self._frames: dict[str, str] = {
            f.get("frameId", ""): _clean(f.get("url", ""))
            for f in frames
            if f.get("frameId")
        }

    def _resolve_frame_url(self, frame_id: str) -> str:
        """URL-ul frame-ului după `frameId`. '' dacă nu e cunoscut (cerința 4:
        NU inventa valori)."""
        if not frame_id:
            return ""
        return self._frames.get(frame_id, "")

    def forget(self, req_id: str) -> None:
        self.requests.pop(req_id, None)
        self.redirects.pop(req_id, None)

    # --- Utilitare ---------------------------------------

    @staticmethod
    def _initiator_url(raw: Any) -> str:
        """Extrage URL-ul de initiator din CDP `initiator`.

        Structura reală:
        - `{"type": "script", "url": "https://h/entry.js"}` (initiator JS)
        - `{"type": "userInteraction", ...}` (click — nu URL de script)
        - `{"type": "other", "url": "https://h/orig.html"}` (origin)
        - `None` / absent.
        """
        if isinstance(raw, dict):
            # `url` e URL-ul script-ului; `origin` e origin-ul paginii.
            # `url` e mai specific — îl preferăm dacă e disponibil.
            return raw.get("url") or raw.get("origin") or ""
        if isinstance(raw, str):
            return raw
        return ""

    def _evict(self) -> None:
        if len(self.requests) > self.max_requests:
            excess = len(self.requests) - self.max_requests
            for key in list(self.requests)[:excess]:
                self.requests.pop(key, None)
                self.redirects.pop(key, None)

    def masked_url(self, url: str) -> str:
        """Alias public pentru log: maschează tokenii, nu și forma URL-ului."""
        return mask_url(url)


class CdpObserver:
    """Subscrivant la evenimente CDP pe o pagina Playwright existentă.

    Nu deschide un browser separat; folosește `context.new_cdp_session(page)`
    (Chromium/Chrome). Evenimentele sunt pasate unui callback; `CdpObserver`
    nu emite direct la UI.

    Dacă `Network.enable` eșuează după crearea sesiunii, sesiunea e curățată
    (cerința 6 din pas3): `detach()` e apelat automat și `session` e setat la
    `None`.
    """

    def __init__(self, correlator: "CdpCorrelator | None" = None) -> None:
        self._correlator = correlator or CdpCorrelator()
        self._session: Any = None
        self._on_meta: Callable[[dict[str, Any]], None] | None = None

    @property
    def correlator(self) -> CdpCorrelator:
        return self._correlator

    @property
    def session(self) -> Any:
        return self._session

    def set_on_meta(self, callback: Callable[[dict[str, Any]], None] | None) -> None:
        """Callback invocat pentru fiecare eveniment `Network.responseReceived`
        care are un URL. E locul unde `Capture` / `SnifferMixin` se conectează.
        """
        self._on_meta = callback

    async def attach(self, context, page) -> bool:
        """Deschide o sesiune CDP pe pagina existentă și abonează evenimentele.

        Returnează `True` dacă CDP e activ; `False` dacă nu e disponibil
        sau dacă `Network.enable` a eșuat (în care caz sesiunea e curățată,
        cerința 6 din pas3).

        Maparea `frameId` ↔ URL e populată separat prin
        `Capture.register_frames()` (care cheamă `Page.getFrameTree`).
        """
        session = None
        try:
            session = await context.new_cdp_session(page)
        except Exception:  # noqa: BLE001 - nu e Chromium sau CDP indisponibil
            return False

        try:
            await session.send("Network.enable")
        except Exception:  # noqa: BLE001 - `Network.enable` eșuat: curățăm sesiunea
            try:
                await session.detach()
            except Exception:
                pass
            return False

        self._session = session

        session.on("Network.requestWillBeSent", self._on_request_will_be_sent)
        session.on("Network.requestWillBeSentExtraInfo",
                   self._on_request_extra_info)
        session.on("Network.responseReceived", self._on_response_received)
        session.on("Network.loadingFailed", self._on_loading_failed)
        return True

    async def detach(self) -> None:
        """Închide sesiunea CDP fără a afecta pagina sau alte funcționalități.

        Detașarea nu trimite `Network.disable` dacă sesiunea e deja închisă;
        `Network.disable` e trimis doar dacă eșecul `Network.enable` nu a
        fost deja curățat.
        """
        session = self._session
        self._session = None
        if session is None:
            return
        try:
            session.remove_listener("Network.requestWillBeSent",
                                    self._on_request_will_be_sent)
            session.remove_listener("Network.requestWillBeSentExtraInfo",
                                   self._on_request_extra_info)
            session.remove_listener("Network.responseReceived",
                                   self._on_response_received)
            session.remove_listener("Network.loadingFailed",
                                   self._on_loading_failed)
            await session.send("Network.disable")
            await session.detach()
        except Exception:  # noqa: BLE001 - sesiunea e deja închisă / pagina s-a dus
            pass

    # --- handleri (toți async-free, nu aruncă) -------------

    def _on_request_will_be_sent(self, event: dict) -> None:
        try:
            self._correlator.on_request_will_be_sent(event)
        except Exception:  # noqa: BLE001
            pass

    def _on_request_extra_info(self, event: dict) -> None:
        try:
            self._correlator.on_request_extra_info(event)
        except Exception:  # noqa: BLE001
            pass

    def _on_response_received(self, event: dict) -> None:
        meta = self._correlator.on_response_received(event)
        if meta is None:
            return
        if self._on_meta is not None:
            try:
                self._on_meta(meta)
            except Exception:  # noqa: BLE001
                pass

    def _on_loading_failed(self, event: dict) -> None:
        # `loadingFailed` e util doar pentru deduplicare / log; nu păstrăm
        # candidați pentru el (cerința 3 din pas1).
        self._correlator.forget(event.get("requestId", ""))

    # --- utilitar de log opțional --------------------------

    @staticmethod
    def log_line(meta: dict[str, Any]) -> str | None:
        """O linie de log opțională (URL mascat). Null dacă debug off."""
        if not os.getenv("TVTESTER_CDP_DEBUG"):
            return None
        return (f"[cdp] {meta.get('resource_type')} [{meta.get('status')}]: "
                f"{mask_url(meta.get('url', ''))}")
