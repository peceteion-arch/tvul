"""Replayer V1: reproduce pe o pagină deja deschisă clickurile unui workflow înregistrat.

Nu deschide browser sau tab și nu detectează streamuri: acestea rămân la apelant.
Acțiunile `navigate` / `frame_navigate` sunt efecte ale clickurilor: se așteaptă, nu se execută.
Nimic nu se alege aproximativ: element și frame identificate unic, altfel replay-ul se oprește.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from urllib.parse import parse_qsl, urlsplit

from playwright.async_api import Error as PlaywrightError

from ..catalog.workflow import SCHEMA_VERSION, validate_workflow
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
SUPPORTED_SCHEMA_VERSIONS = (SCHEMA_VERSION,)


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
    if isinstance(workflow, dict):
        version = workflow.get("schema_version")
        if version is None:
            return "lipsește schema_version"
        if type(version) is not int:
            return "schema_version invalidă"
        if version not in SUPPORTED_SCHEMA_VERSIONS:
            return f"schema_version {version} nesuportată"
    reason = validate_workflow(workflow)
    if reason:
        return reason
    actions = workflow["actions"]
    if not all(type(a.get("seq")) is int for a in actions):
        return "acțiune fără număr de ordine"
    if len({a["seq"] for a in actions}) != len(actions):
        return "numere de ordine duplicate"
    last_click = 0
    for action in sorted(actions, key=lambda a: a["seq"]):
        label = f"acțiunea {action['seq']}"
        if action.get("type") not in _TYPES:
            return f"{label}: tip necunoscut"
        frame = action.get("frame")
        if not isinstance(frame, dict) or not isinstance(frame.get("url"), str):
            return f"{label}: frame lipsă"
        chain = frame.get("chain")
        if chain is not None and not (isinstance(chain, list)
                                      and all(isinstance(step, dict) for step in chain)):
            return f"{label}: lanț de frame-uri invalid"
        if action["type"] == "click":
            last_click = action["seq"]
            continue
        after = action.get("after_seq")
        # Recorder-ul pune 0 la încărcare, altfel numărul ultimului click dinainte.
        if type(after) is not int or after != last_click and not (
                after == 0 and action["type"] == "navigate"):
            return f"{label}: after_seq nu indică clickul care a provocat navigarea"
        if action["type"] == "frame_navigate" and chain == []:
            return f"{label}: navigare de iframe fără iframe"
    return ""


def url_changed(source) -> bool:
    """True dacă workflow-ul a fost înregistrat pentru alt URL decât cel actual al sursei.

    Înregistrările vechi nu au `workflow_url`; pentru ele se compară cu `initial_url`,
    mascat exact cum îl maschează Recorder-ul (niciun parametru nu este eliminat).
    """
    if source.workflow is None:
        return False
    if source.workflow_url:
        return source.workflow_url != source.url
    initial = source.workflow.get("initial_url") if isinstance(source.workflow, dict) else None
    return isinstance(initial, str) and sanitize_url(source.url) != initial


def change_url(source, url: str) -> bool:
    """Schimbă URL-ul păstrând ID-ul și workflow-ul; True dacă trebuie reînregistrat."""
    if source.workflow is not None and not source.workflow_url and not url_changed(source):
        source.workflow_url = source.url
    source.url = url
    return url_changed(source)


def source_problem(source) -> str:
    """"" dacă workflow-ul sursei poate fi executat acum; altfel motivul."""
    reason = check_workflow(source.workflow)
    if reason:
        return reason
    if type(source.workflow_version) is not int or source.workflow_version < 1:
        return "workflow_version lipsă sau invalidă"
    if url_changed(source):
        return "URL-ul sursei s-a modificat; reînregistrează workflow-ul"
    return ""


def _path(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}{parts.path}"


def _same_url(live: str, recorded: str) -> bool:
    """URL-urile salvate sunt mascate; parametrii volatili pot diferi între rulări."""
    live = sanitize_url(live)
    if live == recorded:
        return True
    return (live.startswith("http") and _path(live) == _path(recorded)
            and _query_keys(live) == _query_keys(recorded))


def _query_keys(url: str) -> list[str]:
    return sorted(k for k, _ in parse_qsl(urlsplit(url).query, keep_blank_values=True))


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

    # Calea structurală contează numai dacă pornește de la un ID; altfel indică doar o poziție.
    stable = [l for l in locators
              if not l.get("structural") or str(l.get("value", "")).startswith("#")]
    exact = [f for f in children if sanitize_url(f.url) == url]
    if exact:
        # `about:`/`data:` nu identifică nimic: sunt obligatorii numele sau locatorii.
        if len(exact) == 1 and url.startswith("http"):
            # Un locator stabil care indică alt element infirmă potrivirea de URL.
            recorded, _ = await _find(parent, stable, structural=True)
            if recorded is None or await matching(exact, stable):
                return exact[0], ""
            return None, "frame neconfirmat"
        named = [f for f in exact if name and f.name == name]
        if len(named) == 1:
            return named[0], ""
        located = await matching(named or exact, locators)
        return (located[0], "") if len(located) == 1 else (None, "frame ambiguu")

    # URL doar asemănător sau schimbat: URL-ul nu dovedește nimic, trebuie o a doua dovadă.
    similar = [f for f in children if _same_url(f.url, url)]
    if similar:
        frames = similar
    else:
        host = urlsplit(url).netloc
        frames = [f for f in children
                  if (name and f.name == name) or (host and urlsplit(f.url).netloc == host)]
    named = [f for f in frames if name and f.name == name]
    if similar and len(named) == 1:
        return named[0], ""
    located = await matching(named or frames, stable)
    if len(located) == 1:
        return located[0], ""
    if located or len(frames) > 1:
        return None, "frame ambiguu"
    return None, "frame neconfirmat" if frames else "frame negăsit"


async def _resolve(page, chain: list):
    frame, reason = page.main_frame, ""
    for step in chain:
        frame, reason = await _child_frame(frame, step)
        if frame is None:
            break
    return frame, reason


class WorkflowReplayer:
    def __init__(self, page, workflow: dict, on_progress=None) -> None:
        self.page = page
        self.workflow = workflow
        self._progress = on_progress or (lambda text: None)
        self._navigations: list[tuple] = []             # (frame, URL în momentul navigării)
        self._confirmed: set[int] = set()               # fiecare navigare confirmă o acțiune

    def _on_navigated(self, frame) -> None:
        self._navigations.append((frame, frame.url))

    async def run(self) -> ReplayResult:
        problem = check_workflow(self.workflow)
        if problem:
            return ReplayResult(INCOMPATIBLE, problem)
        actions = sorted(self.workflow["actions"], key=lambda a: a["seq"])
        total = sum(a["type"] == "click" for a in actions)
        marks: dict[int, int] = {}      # seq de click -> navigările văzute înaintea lui
        done = 0
        self.page.on("framenavigated", self._on_navigated)
        try:
            for action in actions:
                if action["type"] == "click":
                    done += 1
                    self._progress(f"workflow: click {done}/{total}")
                    marks[action["seq"]] = await self._click(action)
                else:
                    await self._await_navigation(action, marks)
            return ReplayResult(SUCCESS)
        except _Stop as stop:
            return ReplayResult(stop.status, stop.detail)
        except PlaywrightError as exc:
            return ReplayResult(ACTION_FAILED, first_line(exc))
        finally:
            self.page.remove_listener("framenavigated", self._on_navigated)

    async def _click(self, action: dict) -> int:
        loop = asyncio.get_running_loop()
        start = loop.time()
        label = f"acțiunea {action['seq']}"
        while True:
            frame, reason = await _resolve(self.page, action["frame"]["chain"])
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

    async def _navigation_index(self, action: dict, mark: int) -> int | None:
        """Navigarea de după click care corespunde acțiunii: aceeași pagină sau același iframe."""
        url, chain = action["frame"]["url"], action["frame"].get("chain")
        main = self.page.main_frame
        seen = [(i, frame) for i, (frame, live) in enumerate(self._navigations)
                if i >= mark and i not in self._confirmed and _same_url(live, url)]
        if action["type"] == "navigate":
            return next((i for i, frame in seen if frame == main), None)
        seen = [(i, frame) for i, frame in seen if frame != main]
        if chain:
            target, _ = await _resolve(self.page, chain)
            return next((i for i, frame in seen if frame == target), None)
        # Fără lanț înregistrat: numai URL identic, într-un singur iframe.
        seen = [(i, frame) for i, frame in seen if sanitize_url(self._navigations[i][1]) == url]
        return seen[0][0] if len({frame for _, frame in seen}) == 1 else None

    async def _await_navigation(self, action: dict, marks: dict) -> None:
        mark = marks.get(action["after_seq"])
        if mark is None:
            return                  # navigare de la încărcare, fără click care să o provoace
        loop = asyncio.get_running_loop()
        start = loop.time()
        while (index := await self._navigation_index(action, mark)) is None:
            if loop.time() - start >= NAVIGATION_TIMEOUT_S:
                what = "pagina" if action["type"] == "navigate" else "iframe-ul"
                raise _Stop(TIMEOUT, f"acțiunea {action['seq']}: {what} nu a navigat")
            await asyncio.sleep(_POLL_S)
        self._confirmed.add(index)
        if action["type"] == "navigate":
            await self.page.wait_for_load_state("domcontentloaded",
                                                timeout=NAVIGATION_TIMEOUT_S * 1000)
