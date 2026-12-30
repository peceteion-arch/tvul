"""Formatul workflow-ului înregistrat pentru o sursă (fără dependențe de browser)."""

from __future__ import annotations

from typing import Any

SCHEMA_VERSION = 1
MAX_ACTIONS = 500


def validate_workflow(workflow: Any) -> str:
    """"" dacă workflow-ul e complet și poate fi salvat; altfel motivul.

    Primește și JSON deteriorat: nicio structură greșită nu produce excepții.
    """
    if not isinstance(workflow, dict):
        return "format necunoscut"
    version = workflow.get("schema_version")
    if type(version) is not int or version != SCHEMA_VERSION:
        return "format necunoscut"
    actions = workflow.get("actions")
    url = workflow.get("initial_url")
    if not isinstance(url, str) or not url or not isinstance(actions, list):
        return "lipsește URL-ul inițial sau lista de acțiuni"
    if len(actions) > MAX_ACTIONS:
        return f"peste {MAX_ACTIONS} acțiuni"
    if not all(isinstance(a, dict) for a in actions):
        return "lista de acțiuni conține elemente invalide"
    clicks = [a for a in actions if a.get("type") == "click"]
    if not clicks:
        return "niciun click înregistrat"
    for click in clicks:
        reason = _click_problem(click)
        if reason:
            return f"acțiunea {click.get('seq')}: {reason}"
    return ""


def _click_problem(click: dict) -> str:
    frame = click.get("frame")
    chain = frame.get("chain") if isinstance(frame, dict) else None
    if not isinstance(chain, list) or not all(isinstance(step, dict) for step in chain):
        return "frame-ul nu a putut fi identificat"
    locators = click.get("locators")
    if not isinstance(locators, list) or not all(isinstance(loc, dict) for loc in locators):
        return "locatori invalizi"
    if not any(type(loc.get("count")) is int and loc["count"] == 1 for loc in locators):
        return "niciun locator nu identifică unic elementul"
    return ""


def click_count(workflow: dict | None) -> int:
    actions = workflow.get("actions") if isinstance(workflow, dict) else None
    if not isinstance(actions, list):
        return 0
    return sum(isinstance(a, dict) and a.get("type") == "click" for a in actions)
