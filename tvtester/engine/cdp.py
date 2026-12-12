"""Observare CDP a traficului de pe pagina Chrome existentă (fără al doilea browser).

Playwright expune CDP prin `context.new_cdp_session(page)`. Aici subscrivorii la
`Network.responseReceived` (și opțional `Network.requestWillBeSent` /
`Network.requestWillBeSentExtraInfo` / `Network.loadingFailed`) pentru a extrage
metadate pe care Playwright le pierd: initiator URL, tipul exact de resource,
status, content-type și frame în care s-a cerut.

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


class CdpCorrelator:
    """Corelează request/response/redirect/initiator din evenimente CDP.

    `requests[requestId]` ține metoda, URL-ul și initiator-ul (dacă e cunoscut).
    `redirects[requestId]` ține URL-ul de la care a pornit redirect-ul (pentru
    URL-uri de stream care trec printr-o lanț de redirect-uri).

    Toate valorile sunt curățate (fără caractere de control) și fără
    headerii sensibili.
    """

    def __init__(self, max_requests: int = 500) -> None:
        self.max_requests = max_requests
        self.requests: dict[str, dict[str, Any]] = {}
        self.redirects: dict[str, dict[str, Any]] = {}

    # --- Evenimente Network -----------------------------

    def on_request_will_be_sent(self, event: dict[str, Any]) -> None:
        """`Network.requestWillBeSent` (sau `requestWillBeSentExtraInfo`)."""
        req_id = event.get("requestId", "")
        if not req_id:
            return

        request = event.get("request") or {}
        url = _clean(request.get("url") or event.get("url") or "")
        method = _clean(request.get("method") or "GET")
        headers = request.get("headers") or {}
        content_type = _clean(headers.get("content-type") or "")
        referer = _clean(headers.get("referer") or "")

        # ExtraInfo aduce `initiator` (de ex. {"type": "script", "url": "..."}).
        # `initiatorType` e doar un *etichetă* (userInteraction/timer/script) —
        # nu e un URL. URL-ul vine din `initiator.url` sau `initiator.origin`.
        initiator_url = _clean(self._initiator_url(event.get("initiator")))

        entry = {
            "url": url,
            "method": method,
            "content_type": content_type,
            "referer": referer,
            "initiator_url": initiator_url,
            "redirected_from": "",
        }

        # `requestWillBeSent` poate fi re-emis la redirect; păstrăm prima
        # apariție ca referință de initiator.
        if req_id in self.requests:
            prev = self.requests[req_id]
            if not prev.get("initiator_url") and initiator_url:
                entry["initiator_url"] = initiator_url
            else:
                entry["initiator_url"] = prev.get("initiator_url", "")
            entry["redirected_from"] = prev.get("url", "")

        self.requests[req_id] = entry
        self._evict()

    def on_redirect(self, event: dict[str, Any]) -> None:
        """`Network.redirect` (rare; folosit când CDP nu re-emite `requestWillBeSent`)."""
        req_id = event.get("requestId", "")
        if not req_id:
            return
        self.redirects[req_id] = {"from": _clean(event.get("oldUrl", "")),
                                  "to": _clean(event.get("newUrl", ""))}

    def on_response_received(self, event: dict[str, Any]) -> dict[str, Any] | None:
        """`Network.responseReceived` — construiește metadate pentru un candidat.

        Returnează dict cu `{url, referer, method, status, content_type,
        resource_type, frame_url, initiator_url}` sau `None` dacă nu avem
        informații. NU decide dacă e stream.
        """
        resp = event.get("response") or {}
        req_id = event.get("requestId", "")
        params = event.get("params") or {}

        url = _clean(resp.get("url") or "")
        if not url:
            return None

        status = int(resp.get("status") or 0)
        resp_headers = resp.get("headers") or {}
        content_type = _clean(resp_headers.get("content-type", ""))
        resource_type = _clean(params.get("type", "") or resp.get("resourceType", ""))

        req_info = self.requests.get(req_id, {})
        referrer = _clean(req_info.get("referer", "")) or _clean(
            resp_headers.get("referer", "")
        )

        initiator_url = _clean(req_info.get("initiator_url", ""))

        return {
            "url": url,
            "referer": referrer,
            "method": req_info.get("method", "GET"),
            "status": status,
            "content_type": content_type,
            "resource_type": (resource_type or "unknown").lower(),
            "frame_url": "",  # `frameId` e opac; URL-ul de frame nu e aici.
            "initiator_url": initiator_url,
        }

    def forget(self, req_id: str) -> None:
        self.requests.pop(req_id, None)
        self.redirects.pop(req_id, None)

    # --- Utilitare ---------------------------------------

    @staticmethod
    def _initiator_url(raw: Any) -> str:
        """Extrage URL-ul de initiator din CDP `initiator` (dict sau string).

        CDP `initiator` poate fi `{"type": "script", "url": "..."}` sau
        `{"type": "other", "url": ""}`; la redirecționări e șir simplu.
        """
        if isinstance(raw, dict):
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

    Nu e obligatoriu: dacă CDP nu e disponibil (ex. Firefox, sau context
    non-Chromium), `attach()` returnează `False` și restul fluxului
    funcționează.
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

        Returnează `True` dacă CDP e activ; `False` dacă nu e disponibil.
        NU închide browserul / pagina / contextul.
        """
        try:
            self._session = await context.new_cdp_session(page)
        except Exception:  # noqa: BLE001 - nu e Chromium sau CDP indisponibil
            return False

        try:
            await self._session.send("Network.enable")
        except Exception:  # noqa: BLE001
            return False

        self._session.on("Network.requestWillBeSent", self._on_request_will_be_sent)
        self._session.on("Network.requestWillBeSentExtraInfo",
                         self._on_request_extra_info)
        self._session.on("Network.responseReceived", self._on_response_received)
        self._session.on("Network.loadingFailed", self._on_loading_failed)
        return True

    async def detach(self) -> None:
        if self._session is None:
            return
        try:
            self._session.remove_listener("Network.requestWillBeSent",
                                          self._on_request_will_be_sent)
            self._session.remove_listener("Network.requestWillBeSentExtraInfo",
                                          self._on_request_extra_info)
            self._session.remove_listener("Network.responseReceived",
                                          self._on_response_received)
            self._session.remove_listener("Network.loadingFailed",
                                          self._on_loading_failed)
            await self._session.send("Network.disable")
            await self._session.detach()
        except Exception:  # noqa: BLE001
            pass
        self._session = None

    # --- handleri (toți async-free, nu aruncă) -------------

    def _on_request_will_be_sent(self, event: dict) -> None:
        try:
            self._correlator.on_request_will_be_sent(event)
        except Exception:  # noqa: BLE001
            pass

    def _on_request_extra_info(self, event: dict) -> None:
        try:
            self._correlator.on_request_will_be_sent(event)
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
