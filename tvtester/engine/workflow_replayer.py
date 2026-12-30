"""Replayer V1: reproduce pe o pagină deja deschisă clickurile unui workflow înregistrat.

Nu deschide browser sau tab și nu detectează streamuri: acestea rămân la apelant.
Acțiunile `navigate` / `frame_navigate` sunt efecte ale clickurilor: se așteaptă, nu se execută.
Nimic nu se alege aproximativ: element și frame identificate unic, altfel replay-ul se oprește.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from urllib.parse import urlsplit

from playwright.async_api import Error as PlaywrightError

from ..catalog.workflow import validate_workflow
from ..util import first_line
from .recorder import sanitize_url

SUCCESS = "succes"
ACTION_FAILED = "acțiune eșuată"
TIMEOUT = "timeout"
INCOMPATIBLE = "workflow incompatibil"

ELEMENT_TIMEOUT_S = 20.0    # apariția frame-ului și a elementului
NAVIGATION_TIMEOUT_S = 20.0
_STRUCTURAL_AFTER_S = 2.0   # calea structurală DOM se acceptă abia după ce pagina s-a așezat
_SETTLE_S = 0.5
_CALL_S = 5.0               # plafon pentru un apel Playwright fără timeout propriu
_POLL_S = 0.2
_TYPES = ("click", "navigate", "frame_navigate")


@dataclass(frozen=True)
class ReplayResult:
    status: str
    detail: str = ""

    @property
    def ok(self) -> bool:
        return self.status == SUCCESS


class _Stop(Exception):
    def __init__(self, status: str, detail: str) -> None:
        super().__init__(detail)
        self.status, self.detail = status, detail


def check_workflow(workflow) -> str:
    """"" dacă workflow-ul poate fi executat în siguranță; altfel motivul."""
    reason = validate_workflow(workflow)
    if reason:
        return reason
    actions = workflow["actions"]
    if not all(type(a.get("seq")) is int for a in actions):
        return "acțiune fără număr de ordine"
    if len({a["seq"] for a in actions}) != len(actions):
        return "numere de ordine duplicate"
    for action in actions:
        if action.get("type") not in _TYPES:
            return f"acțiunea {action['seq']}: tip necunoscut"
        frame = action.get("frame")
        if not isinstance(frame, dict) or not isinstance(frame.get("url"), str):
            return f"acțiunea {action['seq']}: frame lipsă"
    return ""


def _path(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}{parts.path}"


def _same_url(live: str, recorded: str) -> bool:
    """URL-urile salvate sunt mascate; parametrii volatili pot diferi între rulări."""
    live = sanitize_url(live)
    return live == recorded or (live.startswith("http") and _path(live) == _path(recorded))


def _build(frame, locator: dict):
    """Locatorul Playwright pentru o intrare V1; None dacă e incompletă."""
    kind, value = locator.get("kind"), locator.get("value")
    if kind == "role":
        role, name = locator.get("role"), locator.get("name")
        return frame.get_by_role(role, name=name, exact=True) if role and name else None
    if not isinstance(value, str) or not value:
        return None
    if kind == "label":
        return frame.get_by_label(value, exact=True)
    if kind == "text":
        return frame.get_by_text(value, exact=True)
    if kind == "testid" and locator.get("attribute"):
        return frame.locator(f"[{locator['attribute']}={json.dumps(value, ensure_ascii=False)}]")
    if kind == "id":
        return frame.locator(f"[id={json.dumps(value, ensure_ascii=False)}]")
    if kind == "css":
        return frame.locator("css=" + value)
    return None


async def _find(frame, locators: list, structural: bool):
    """(locator, "") pentru primul locator care identifică exact un element, altfel (None, motiv).

    Se folosesc doar locatorii unici la înregistrare. Dacă unul semantic a devenit ambiguu,
    calea structurală nu are voie să „aleagă” între elementele identice.
    """
    ambiguous = False
    for entry in locators:
        if entry.get("count") != 1 or (entry.get("structural") and (ambiguous or not structural)):
            continue
        locator = _build(frame, entry)
        if locator is None:
            continue
        try:
            count = await asyncio.wait_for(locator.count(), _CALL_S)
        except (PlaywrightError, asyncio.TimeoutError):
            continue
        if count == 1:
            return locator, ""
        ambiguous = ambiguous or count > 1
    return None, "locator ambiguu" if ambiguous else "element negăsit"


async def _is_frame_element(parent, child, locators: list) -> bool:
    locator, _ = await _find(parent, locators, structural=True)
    if locator is None:
        return False
    found = await asyncio.wait_for(locator.element_handle(timeout=_CALL_S * 1000), _CALL_S)
    owner = await asyncio.wait_for(child.frame_element(), _CALL_S)
    return await asyncio.wait_for(found.evaluate("(a, b) => a === b", owner), _CALL_S)


async def _child_frame(parent, step: dict):
    """(frame, "") pentru iframe-ul înregistrat, altfel (None, motiv). Indexul nu se folosește."""
    url, name = step.get("url"), step.get("name")
    locators = [l for l in step.get("locators") or [] if isinstance(l, dict)]
    if not isinstance(url, str) or not url:
        return None, "frame fără URL în workflow"
    children = [f for f in parent.child_frames if not f.is_detached()]

    async def matching(frames, entries):
        kept = []
        for frame in frames:
            try:
                if await _is_frame_element(parent, frame, entries):
                    kept.append(frame)
            except (PlaywrightError, asyncio.TimeoutError):
                pass
        return kept

    for frames in ([f for f in children if sanitize_url(f.url) == url],
                   [f for f in children if _same_url(f.url, url)]):
        # `about:`/`data:` nu identifică nimic: sunt obligatorii numele sau locatorii.
        if len(frames) == 1 and url.startswith("http"):
            return frames[0], ""
        if frames:
            named = [f for f in frames if name and f.name == name]
            if len(named) == 1:
                return named[0], ""
            located = await matching(named or frames, locators)
            if len(located) == 1:
                return located[0], ""
            return None, "frame ambiguu"

    # URL schimbat: e nevoie de un locator stabil ȘI de același nume sau același host.
    host = urlsplit(url).netloc
    stable = [l for l in locators if not l.get("structural")]
    frames = [f for f in children
              if (name and f.name == name) or (host and urlsplit(f.url).netloc == host)]
    located = await matching(frames, stable)
    if len(located) == 1:
        return located[0], ""
    return None, "frame ambiguu" if located else "frame negăsit"


class WorkflowReplayer:
    def __init__(self, page, workflow: dict, on_progress=None) -> None:
        self.page = page
        self.workflow = workflow
        self._progress = on_progress or (lambda text: None)
        self._navigations: list[tuple[bool, str]] = []   # (frame principal?, URL)

    def _on_navigated(self, frame) -> None:
        self._navigations.append((frame == self.page.main_frame, frame.url))

    async def run(self) -> ReplayResult:
        problem = check_workflow(self.workflow)
        if problem:
            return ReplayResult(INCOMPATIBLE, problem)
        actions = sorted(self.workflow["actions"], key=lambda a: a["seq"])
        total = sum(a["type"] == "click" for a in actions)
        marks: dict[int, int] = {}      # seq de click -> navigările văzute înaintea lui
        warnings: list[str] = []
        done = 0
        self.page.on("framenavigated", self._on_navigated)
        try:
            for action in actions:
                if action["type"] == "click":
                    done += 1
                    self._progress(f"workflow: click {done}/{total}")
                    marks[action["seq"]] = await self._click(action)
                else:
                    await self._await_navigation(action, marks, warnings)
            return ReplayResult(SUCCESS, "; ".join(warnings))
        except _Stop as stop:
            return ReplayResult(stop.status, "; ".join([stop.detail, *warnings]))
        except PlaywrightError as exc:
            return ReplayResult(ACTION_FAILED, first_line(exc))
        finally:
            self.page.remove_listener("framenavigated", self._on_navigated)

    async def _click(self, action: dict) -> int:
        loop = asyncio.get_running_loop()
        start = loop.time()
        label = f"acțiunea {action['seq']}"
        while True:
            frame, reason = self.page.main_frame, ""
            for step in action["frame"]["chain"]:
                frame, reason = await _child_frame(frame, step)
                if frame is None:
                    break
            locator = None
            if frame is not None:
                locator, reason = await _find(frame, action["locators"],
                                              loop.time() - start >= _STRUCTURAL_AFTER_S)
            if locator is not None:
                break
            if loop.time() - start >= ELEMENT_TIMEOUT_S:
                status = ACTION_FAILED if "ambigu" in reason else TIMEOUT
                raise _Stop(status, f"{label}: {reason}")
            await asyncio.sleep(_POLL_S)
        mark = len(self._navigations)
        left = max(ELEMENT_TIMEOUT_S - (loop.time() - start), _CALL_S)
        try:
            await locator.click(timeout=left * 1000)
        except PlaywrightError as exc:
            raise _Stop(ACTION_FAILED, f"{label}: click eșuat ({first_line(exc)})") from exc
        await asyncio.sleep(_SETTLE_S)
        return mark

    async def _await_navigation(self, action: dict, marks: dict, warnings: list) -> None:
        mark = marks.get(action.get("after_seq"))
        if mark is None:
            return                  # navigare de la încărcare, fără click care să o provoace
        main = action["type"] == "navigate"
        url = action["frame"]["url"]
        loop = asyncio.get_running_loop()
        start = loop.time()
        while not any(is_main == main and _same_url(seen, url)
                      for is_main, seen in self._navigations[mark:]):
            if loop.time() - start >= NAVIGATION_TIMEOUT_S:
                if main:
                    raise _Stop(TIMEOUT, f"acțiunea {action['seq']}: pagina nu a navigat")
                # Un iframe lipsă oprește oricum replay-ul dacă un click următor are nevoie de el.
                warnings.append(f"acțiunea {action['seq']}: navigarea iframe nu a apărut")
                return
            await asyncio.sleep(_POLL_S)
        if main:
            await self.page.wait_for_load_state("domcontentloaded",
                                                timeout=NAVIGATION_TIMEOUT_S * 1000)
