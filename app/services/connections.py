"""Keys for outside services, typed into the Connections panel.

They are kept in one file beside the database that only this user can read, so they are
in neither the JSON backup nor a copy of the database. Nothing here ever hands a saved
key to a page: the panel is told only whether there is one.

A service set up in the environment wins over a saved one, and can't be changed from the
page.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import logging
import os
import re
import secrets
from collections.abc import Iterator
from typing import NamedTuple

from flask import current_app, g

from ..db import utcnow_iso

logger = logging.getLogger(__name__)

FILE = ".connections.json"
_MAX_LENGTH = 4096
_PRINTABLE = re.compile(r"[!-~]+")  # no spaces or line breaks: these go in HTTP headers


class Service(NamedTuple):
    label: str
    fields: dict[str, str]          # what the panel asks for -> the environment setting
    optional: tuple[str, ...] = ()


SERVICES = {
    "t212-gia": Service("Trading 212 Invest", {"key": "T212_API_KEY", "secret": "T212_API_SECRET"}),
    "t212-isa": Service("Trading 212 Stocks ISA",
                        {"key": "T212_ISA_API_KEY", "secret": "T212_ISA_API_SECRET"}),
    "claude": Service("Claude", {"key": "ANTHROPIC_API_KEY"}),
    "gemini": Service("Gemini", {"key": "GEMINI_API_KEY"}),
    "lumo": Service("Lumo", {"key": "LUMO_API_KEY"}),
    "ollama": Service("Ollama", {"url": "OLLAMA_URL", "key": "OLLAMA_API_KEY"}, ("key",)),
}
_BY_SETTING = {name: (sid, field) for sid, s in SERVICES.items() for field, name in s.fields.items()}
_FIELD_LABEL = {"key": "key", "secret": "secret", "url": "address"}


class InvalidConnection(ValueError):
    """Something to tell the user. Never contains what they typed."""


def _path() -> str:
    folder = os.path.dirname(os.path.abspath(current_app.config["DB_PATH"]))
    return os.path.join(folder, FILE)


def _read(changing: bool = False) -> dict[str, dict]:
    """The saved connections. A damaged file counts as none, and is put aside before a new
    one takes its place (`changing`): the other keys may still be readable in it."""
    path = _path()
    try:
        with open(path) as f:
            data = json.load(f)
        return {k: v for k, v in data.items() if k in SERVICES and isinstance(v, dict)}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, AttributeError):
        aside = f"{path}.damaged-{utcnow_iso().replace(':', '')}-{secrets.token_hex(2)}"
        if changing:
            os.replace(path, aside)
            os.chmod(aside, 0o600)
        logger.error("%s can't be read: add the keys again under Connections%s", FILE,
                     f". The damaged one is kept as {os.path.basename(aside)}" if changing else "")
        return {}


@contextlib.contextmanager
def _changing() -> Iterator[dict[str, dict]]:
    """The saved connections, to change. Written whole when the block ends, one worker
    at a time, so neither a crash nor two saves at once can lose a key."""
    path = _path()
    folder = os.open(os.path.dirname(path), os.O_RDONLY)
    try:
        fcntl.flock(folder, fcntl.LOCK_EX)  # released when the folder is closed
        data = _read(changing=True)
        yield data
        tmp = f"{path}.{secrets.token_hex(4)}.tmp"
        try:
            with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
                json.dump(data, f)
            os.replace(tmp, path)
        except BaseException:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(tmp)
            raise
    finally:
        os.close(folder)


def _environment(name: str) -> str:
    return str(current_app.config.get(name) or "").strip()


def in_environment(sid: str) -> bool:
    return any(_environment(n) for n in SERVICES[sid].fields.values())


def saved(sid: str) -> dict:
    """A saved connection's fields and facts, or {}."""
    return _read().get(sid, {})


def value(name: str) -> str:
    """A setting: from the environment, else from the panel."""
    fixed = _environment(name)
    if fixed or name not in _BY_SETTING:
        return fixed
    sid, field = _BY_SETTING[name]
    trial = g.get("connection_trial")
    if trial and trial[0] == sid:
        return trial[1].get(field, "")
    if in_environment(sid):  # never one part from each
        return ""
    return saved(sid).get(field, "")


@contextlib.contextmanager
def trying(sid: str, fields: dict[str, str]) -> Iterator[None]:
    """Use these fields for the rest of the block, without saving them."""
    g.connection_trial = (sid, fields)
    try:
        yield
    finally:
        g.pop("connection_trial", None)


def clean(sid: str, given: dict) -> dict[str, str]:
    """The fields for this service from a request, checked."""
    service, out = SERVICES[sid], {}
    for field in service.fields:
        raw = given.get(field)
        text = raw.strip() if isinstance(raw, str) else ""
        if not text:
            if field in service.optional:
                continue
            raise InvalidConnection(f"Enter the {_FIELD_LABEL[field]}.")
        if len(text) > _MAX_LENGTH or not _PRINTABLE.fullmatch(text):
            raise InvalidConnection(
                f"That {_FIELD_LABEL[field]} has a space or an unusual character in it. "
                "Copy it again.")
        out[field] = text
    return out


def save(sid: str, fields: dict[str, str], **facts) -> None:
    with _changing() as data:
        data[sid] = {**fields, **facts, "saved_at": utcnow_iso()}


def remove(sid: str) -> bool:
    with _changing() as data:
        return data.pop(sid, None) is not None


def overview() -> list[dict]:
    """What the panel shows. No key, or any part of one."""
    data = _read()
    rows = []
    for sid, service in SERVICES.items():
        mine = data.get(sid, {})
        state = "server" if in_environment(sid) else "saved" if mine else "off"
        rows.append({"id": sid, "label": service.label, "state": state,
                     "saved_at": mine.get("saved_at") if state == "saved" else None,
                     "practice": state == "saved" and mine.get("env") == "demo"})
    return rows
