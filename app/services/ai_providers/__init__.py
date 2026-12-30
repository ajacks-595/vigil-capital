"""The AI services the Ask tab can use. See base.py for what each module provides."""
from __future__ import annotations

from types import ModuleType

from . import claude, gemini, lumo, ollama
from .base import AIError, Model, setting
from .http import Refused, Unreachable

__all__ = ["PROVIDERS", "AIError", "Model", "Refused", "Unreachable", "available",
           "configured", "setting"]

PROVIDERS: dict[str, ModuleType] = {m.NAME: m for m in (claude, gemini, lumo, ollama)}


def configured() -> list[ModuleType]:
    return [p for p in PROVIDERS.values() if p.configured()]


def available() -> tuple[list[Model], list[str]]:
    """Every model that can be chosen now, and what is wrong with a service that is
    turned on but offers none."""
    found: list[Model] = []
    problems: list[str] = []
    for provider in configured():
        try:
            found += provider.models()
        except AIError as exc:
            problems.append(str(exc))
    return found, problems
