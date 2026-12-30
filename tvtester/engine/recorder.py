"""Recorder de workflow: acțiunile manuale de pe pagina principală Chrome.

Folosește pagina gestionată de engine; nu deschide alt browser și nu observă rețeaua.
Cât timp se înregistrează, operațiile automate de pe pagina principală sunt refuzate,
ca să nu fie confundate cu gesturile utilizatorului.
"""

from __future__ import annotations

import asyncio
import json
import secrets
import time
import weakref
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from playwright.async_api import Error as PlaywrightError

from ..catalog.workflow import MAX_ACTIONS, SCHEMA_VERSION, validate_workflow
from ..config import PAGE_TIMEOUT_MS
from ..models import Kind
from ..util import first_line, is_http_url, now_iso
from .fallback_probe import is_ad
from .recorder_js import JS_DESCRIBE_ELEMENT, JS_INSTALL, JS_UNINSTALL

_SECRET_WORDS = ("token", "auth", "sig", "key", "pass", "pwd", "sess", "jwt", "code", "secret",
                 "hdnts", "policy", "credential", "email", "user")
_DRAIN_S = 3.0
_LEAVE_ATTEMPTS = 5
_LEAVE_PAUSE_S = 0.2
# Cât timp după un click (sau după încărcarea frame-ului părinte provocată de el)
# mai considerăm că navigarea unui iframe este urmarea acelui click.
_CORRELATE_S = 30.0


def sanitize_url(url: str) -> str:
    """URL fără credențiale: userinfo eliminat, parametri sensibili mascați."""
    try:
        parts = urlsplit(url or "")
    except ValueError:
        return ""
    if parts.scheme not in ("http", "https"):
        return parts.scheme + ":" if parts.scheme else ""

    def mask(text: str) -> str:
        if "=" not in text:
            return "***" if len(text) >= 40 else text
        pairs = [
            (k, "***" if v and (len(v) >= 24 or any(w in k.lower() for w in _SECRET_WORDS)) else v)
            for k, v in parse_qsl(text, keep_blank_values=True)
        ]
        return urlencode(pairs, safe="*/:,")

    return urlunsplit((parts.scheme, parts.netloc.rsplit("@", 1)[-1], parts.path,
                       mask(parts.query) if parts.query else "",
                       mask(parts.fragment) if parts.fragment else ""))


class Recording:
    """O singură înregistrare. Trăiește exclusiv în thread-ul engine-ului."""

    def __init__(self, session: int, url: str, on_action) -> None:
        self.session = session
        self.url = url
        self.page = None
        self.binding = ""
        self.active = True
        self.actions: list[dict] = []
        self.problem = ""                # motivul pentru care workflow-ul e incomplet
        self.loaded_url = ""
        self._on_action = on_action
        self._started = time.monotonic()
        self._tasks: set[asyncio.Task] = set()
        self._frames: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()  # frame -> lanț
        self._last_click = 0
        self._last_click_at = 0.0
        self._caused: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()  # frame -> (click, când)
        self._loading = True             # navigarea inițială nu este o acțiune
        self._handlers: list[tuple[str, object]] = []

    # ---------- atașare / curățare ----------

    async def attach(self, page, binding: str) -> None:
        self.page, self.binding = page, binding
        for event, handler in (("framenavigated", self._on_navigated),
                               ("popup", self._on_popup)):
            page.on(event, handler)
            self._handlers.append((event, handler))
        await self._install()

    async def _install(self) -> None:
        for frame in list(self.page.frames):   # documentele deja încărcate
            try:
                await frame.evaluate(f"{JS_INSTALL}({json.dumps(self.binding)})")
            except PlaywrightError:
                pass

    async def detach(self) -> None:
        self.active = False
        if self.page is None:
            return
        for event, handler in self._handlers:
            try:
                self.page.remove_listener(event, handler)
            except Exception:  # noqa: BLE001 - pagină deja închisă
                pass
        self._handlers.clear()
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        if not self.page.is_closed():
            for frame in list(self.page.frames):
                try:
                    await asyncio.wait_for(frame.evaluate(JS_UNINSTALL, self.binding), 1.0)
                except Exception:  # noqa: BLE001 - frame detașat / blocat
                    pass

    def loaded(self) -> None:
        self._loading = False
        self.loaded_url = sanitize_url(self.page.url)
        for frame in self.page.frames:
            self._spawn(self._chain(frame))

    # ---------- evenimente ----------

    def _spawn(self, coroutine) -> None:
        task = asyncio.ensure_future(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _append(self, action: dict) -> dict | None:
        if len(self.actions) >= MAX_ACTIONS:
            self.problem = f"peste {MAX_ACTIONS} acțiuni"
            return None
        action = {"seq": len(self.actions) + 1,
                  "t_ms": int((time.monotonic() - self._started) * 1000), **action}
        self.actions.append(action)
        return action

    def on_binding(self, frame, data) -> bool:
        """Mesaj din pagină. Întoarce False când ascultătorul trebuie să dispară."""
        if not self.active:
            return False
        if data is None:                  # document nou: doar întreabă dacă înregistrăm
            return True
        if not isinstance(data, dict) or "locators" not in data:
            self.problem = "un element apăsat nu a putut fi descris"
            return True
        locators = data.pop("locators")
        ad = _in_ad(frame)
        action = self._append({
            "type": "click",
            "page_url": sanitize_url(self.page.url),
            "frame": {"url": sanitize_url(frame.url), "chain": None},
            "element": {"tag": data.get("tag", ""), "input_type": data.get("type", ""),
                        "role": data.get("role", "")},
            "locators": locators,
            "diagnostics": {"ad_frame": ad, "auth_field": bool(data.get("auth_field")),
                            "in_shadow_dom": bool(data.get("in_shadow_dom")),
                            "opened_popup": False},
        })
        if action is not None:
            self._last_click = action["seq"]
            self._last_click_at = time.monotonic()
            action["frame"]["chain"] = self._frames.get(frame)
            self._spawn(self._fill_chain(action, frame))
            self._on_action(self)
        return True

    def _on_navigated(self, frame) -> None:
        self._frames.pop(frame, None)
        if _in_ad(frame) or not is_http_url(frame.url):
            return
        self._spawn(self._chain(frame))
        main = frame == self.page.main_frame
        if self._loading:
            return
        if not self._follows_click(frame) and not main:
            return                        # iframe încărcat singur: la deschidere sau mult mai târziu
        url = sanitize_url(frame.url)
        kind = "navigate" if main else "frame_navigate"
        if self.actions and self.actions[-1]["type"] == kind \
                and self.actions[-1]["frame"]["url"] == url:
            return
        action = self._append({"type": kind, "page_url": sanitize_url(self.page.url),
                               "frame": {"url": url, "chain": None},
                               "after_seq": self._last_click})
        if action is not None:
            self._spawn(self._fill_chain(action, frame))

    def _follows_click(self, frame) -> bool:
        """Corelează navigarea cu ultimul click: direct în timp, sau printr-un frame părinte
        a cărui navigare a fost deja corelată (player încărcat în trepte)."""
        if not self._last_click:
            return False
        now = time.monotonic()
        follows = now - self._last_click_at <= _CORRELATE_S
        parent = frame.parent_frame
        while parent is not None and not follows:
            click, when = self._caused.get(parent, (0, 0.0))
            follows = click == self._last_click and now - when <= _CORRELATE_S
            parent = parent.parent_frame
        if follows:
            self._caused[frame] = (self._last_click, now)
        return follows

    def _on_popup(self, _page) -> None:
        for action in reversed(self.actions):
            if action["type"] == "click":
                action["diagnostics"]["opened_popup"] = True
                return

    # ---------- contextul frame-ului ----------

    async def _chain(self, frame) -> list[dict] | None:
        """Drumul de la pagină până la frame ([] = frame-ul principal); None = necunoscut."""
        chain: list[dict] = []
        current = frame
        try:
            while current.parent_frame is not None:
                parent = current.parent_frame
                element = await current.frame_element()
                described = await element.evaluate(JS_DESCRIBE_ELEMENT)
                chain.insert(0, {
                    "url": sanitize_url(current.url),
                    "name": current.name[:64] if len(current.name) <= 64 else "",
                    "index": parent.child_frames.index(current),
                    "locators": described["locators"],
                })
                current = parent
        except (PlaywrightError, ValueError):
            return None
        self._frames[frame] = chain
        return chain

    async def _fill_chain(self, action: dict, frame) -> None:
        chain = await self._chain(frame)
        if chain is not None:
            action["frame"]["chain"] = chain

    # ---------- rezultat ----------

    async def finish(self) -> tuple[dict | None, str]:
        """(workflow, "") sau (None, motiv). Se apelează înainte de `detach`."""
        if self._tasks:
            await asyncio.wait(set(self._tasks), timeout=_DRAIN_S)
        if self.problem:
            return None, self.problem
        workflow = {
            "schema_version": SCHEMA_VERSION,
            "initial_url": sanitize_url(self.url),
            "loaded_url": self.loaded_url,
            "recorded_at": now_iso(),
            "duration_ms": int((time.monotonic() - self._started) * 1000),
            "actions": self.actions,
        }
        reason = validate_workflow(workflow)
        return (None, reason) if reason else (workflow, "")


def _in_ad(frame) -> bool:
    while frame is not None:
        if is_ad(frame.url):
            return True
        frame = frame.parent_frame
    return False


class RecorderMixin:
    """Pornire / oprire / anulare. Trebuie să preceadă sursele și nucleul în MRO."""

    _recording: Recording | None = None

    # ---------- API (thread-ul UI) ----------

    def start_recording(self, session: int, url: str):
        return self.submit(self._start_recording(session, url))

    def stop_recording(self, session: int):
        return self.submit(self._stop_recording(session))

    def cancel_recording(self, session: int):
        return self.submit(self._cancel_recording(session))

    # ---------- implementare (thread-ul engine) ----------

    def _recorder_event(self, session: int, state: str, message: str, **data) -> None:
        self._emit(Kind.RECORDER, f"Recorder: {message}",
                   data={"session": session, "state": state, **data})

    def _on_recorded_action(self, recording: Recording) -> None:
        clicks = sum(a["type"] == "click" for a in recording.actions)
        self._recorder_event(recording.session, "action", f"click #{clicks} înregistrat",
                             count=clicks)

    async def _start_recording(self, session: int, url: str) -> bool:
        def reject(reason: str) -> bool:
            self._recorder_event(session, "failed", reason, reason=reason)
            return False

        if self._recording is not None:
            return reject("există deja o înregistrare activă")
        if not is_http_url(url):
            return reject("URL invalid")
        if self._context is None or self._closing:
            return reject("Chrome nu rulează")

        recording = self._recording = Recording(session, url, self._on_recorded_action)

        def current() -> bool:           # False: anulată / abandonată între două așteptări
            return self._recording is recording

        navigating = False
        try:
            await self._stop_embed_capture()     # o singură captură pe pagina principală
            if not current():
                return False
            self._embed_url = ""
            self._reset_session("recorder")      # traficul nu e atribuit tabului Embed
            page = await self._ensure_page()
            if not current():
                return False
            binding = await self._recorder_binding(page)
            if not current():
                return False
            recording.page = page                # ca `_end_recording` să poată curăța
            page.on("close", self._on_recorded_page_closed)
            await recording.attach(page, binding)
            if not current():
                return False
            navigating = True
            await page.goto(url, wait_until="domcontentloaded", timeout=PAGE_TIMEOUT_MS)
            navigating = False
            if not current():
                return False
            await page.bring_to_front()
            if not current():
                return False
            recording.loaded()
        except Exception as exc:  # noqa: BLE001 - orice eșec lasă recorderul curat
            if not current():                    # anulată: eroarea nu mai interesează
                return False
            if navigating:
                await self._leave_error_page(recording.page)
            if not current():
                return False
            await self._end_recording(recording)
            return reject(first_line(exc))
        except asyncio.CancelledError:
            await self._end_recording(recording)
            raise
        self._recorder_event(session, "recording",
                             "înregistrez. Folosește pagina din Chrome, apoi «Oprește și salvează».")
        return True

    async def _leave_error_page(self, page) -> None:
        """După un `goto` eșuat, pagina de eroare Chrome se poate încărca târziu și ar întrerupe
        navigarea următoare. O înlocuim cu o pagină goală înainte de a elibera recorderul."""
        # Fiecare încercare poate fi întreruptă de pagina de eroare sau de încercarea precedentă,
        # încă în curs. Reluarea imediată nu ajunge: lăsăm întâi navigările să se așeze.
        for attempt in range(_LEAVE_ATTEMPTS):
            try:
                await page.goto("about:blank")
                return
            except Exception as exc:  # noqa: BLE001 - raportăm doar după ultima încercare
                error = exc
                await asyncio.sleep(_LEAVE_PAUSE_S * (attempt + 1))
        self._emit(Kind.WARNING, f"Recorder: pagina nu a fost golită: {first_line(error)}")

    async def _recorder_binding(self, page) -> str:
        """Binding + script de inițializare, o singură dată pe pagină (nu pot fi retrase)."""
        bindings = self.__dict__.setdefault("_recorder_bindings", weakref.WeakKeyDictionary())
        locks = self.__dict__.setdefault("_recorder_locks", weakref.WeakKeyDictionary())
        # O pornire anulată poate fi încă în mijlocul instalării: nu instalăm al doilea binding.
        async with locks.setdefault(page, asyncio.Lock()):
            if page not in bindings:
                name = "__tvt" + secrets.token_hex(6)

                def receive(source, data):
                    recording = self._recording
                    if recording is None or recording.page is not source["page"]:
                        return False
                    return recording.on_binding(source["frame"], data)

                await page.expose_binding(name, receive)
                await page.add_init_script(f"{JS_INSTALL}({json.dumps(name)})")
                bindings[page] = name
            return bindings[page]

    async def _stop_recording(self, session: int) -> dict | None:
        recording = self._recording
        if recording is None or recording.session != session:
            return None
        try:
            workflow, reason = await recording.finish()
        except Exception as exc:  # noqa: BLE001 - finalizarea nu are voie să blocheze recorderul
            workflow, reason = None, first_line(exc)
        except asyncio.CancelledError:
            await self._end_recording(recording)
            raise
        if self._recording is not recording:      # anulată între timp
            return None
        await self._end_recording(recording)
        if workflow is None:
            self._recorder_event(session, "failed", f"workflow nesalvat: {reason}", reason=reason)
        else:
            self._recorder_event(session, "finished", "înregistrare încheiată",
                                 workflow=workflow)
        return workflow

    async def _cancel_recording(self, session: int) -> None:
        recording = self._recording
        if recording is None or recording.session != session:
            return
        await self._end_recording(recording)
        self._recorder_event(session, "cancelled", "înregistrare abandonată")

    async def _end_recording(self, recording: Recording) -> None:
        recording.active = False
        if self._recording is recording:
            self._recording = None
            try:                      # traficul strâns în timpul înregistrării nu se moștenește
                self._reset_session()
            except Exception as exc:  # noqa: BLE001
                self._emit(Kind.WARNING, f"Recorder: resetare incompletă: {first_line(exc)}")
        page = recording.page
        if page is not None:
            try:
                page.remove_listener("close", self._on_recorded_page_closed)
            except Exception:  # noqa: BLE001
                pass
        try:
            await recording.detach()
        except Exception as exc:  # noqa: BLE001 - evenimentul terminal trebuie să ajungă la UI
            self._emit(Kind.WARNING, f"Recorder: curățare incompletă: {first_line(exc)}")

    async def _abort_recording(self, reason: str) -> None:
        recording = self._recording
        if recording is None:
            return
        # Întâi evenimentul: la închiderea Chrome curățarea poate fi întreruptă.
        self._recorder_event(recording.session, "failed", f"workflow nesalvat: {reason}",
                             reason=reason)
        await self._end_recording(recording)

    def _on_recorded_page_closed(self, _page) -> None:
        if not self._closing:
            asyncio.ensure_future(self._abort_recording("tabul înregistrat a fost închis"))

    async def _shutdown(self) -> None:
        try:
            await self._abort_recording("Chrome a fost închis")
        finally:
            await super()._shutdown()

    # ---------- operații automate refuzate în timpul înregistrării ----------

    def _busy_recording(self) -> bool:
        if self._recording is None:
            return False
        self._emit(Kind.WARNING, "Înregistrare în curs: oprește sau abandonează recorderul "
                                 "înainte de a folosi pagina principală.")
        return True

    async def _open_page(self, url: str) -> bool:
        return False if self._busy_recording() else await super()._open_page(url)

    async def _open_channel(self, channel_url: str, _retry: bool = True) -> None:
        if not self._busy_recording():
            await super()._open_channel(channel_url, _retry)

    async def _leave_and_open(self, url: str) -> bool:
        return False if self._busy_recording() else await super()._leave_and_open(url)

    async def _reload_channel(self) -> None:
        if not self._busy_recording():
            await super()._reload_channel()

    async def _close_channel(self) -> None:
        if not self._busy_recording():
            await super()._close_channel()

    async def _read_channels(self):
        return [] if self._busy_recording() else await super()._read_channels()

    async def _play(self) -> None:
        if not self._busy_recording():
            await super()._play()
