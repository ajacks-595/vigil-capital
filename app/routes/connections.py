"""The Connections panel: add, replace and remove the keys for outside services.

A key goes in and is never sent back out (see services/connections.py). Each is tried
first, so only one that works is kept."""
from __future__ import annotations

from flask import Blueprint, request

from ..services import ai_providers, connections, t212
from .api import api_error, api_ok

bp = Blueprint("connections", __name__, url_prefix="/api/connections")
_T212 = {"t212-gia": "GIA", "t212-isa": "ISA"}
_AI = {"claude": "anthropic", "gemini": "gemini", "lumo": "lumo", "ollama": "ollama"}


def _overview() -> list[dict]:
    rows = connections.overview()
    fixed = t212.accounts_in_environment()
    for row in rows:
        if row["id"] in _T212:  # T212_ACCOUNT_TYPE can make the first key the ISA's
            on = _T212[row["id"]] in fixed
            if on or row["state"] == "server":
                row.update(state="server" if on else "off", saved_at=None, practice=False)
    return rows


@bp.get("")
def list_connections():
    return api_ok(_overview())


@bp.put("/<sid>")
def put_connection(sid: str):
    """`{key, secret?, url?, confirm?}`. Answers `{saved: false, looks_like}` when a
    Trading 212 key seems to be for the other account; send `confirm` to save it anyway."""
    if sid not in connections.SERVICES:
        return api_error("unknown service", 404)
    if next(r for r in _overview() if r["id"] == sid)["state"] == "server":
        return api_error("This one is set in the server's settings file. Change it there.", 409)
    given = request.get_json(silent=True)
    given = given if isinstance(given, dict) else {}
    try:
        fields = connections.clean(sid, given)
        if sid in _T212:
            return _put_t212(sid, fields, given.get("confirm") is True)
        with connections.trying(sid, fields):
            checked = ai_providers.PROVIDERS[_AI[sid]].check()
    except (connections.InvalidConnection, ai_providers.AIError) as exc:
        return api_error(str(exc), 400)
    except t212.T212RateLimitError as exc:
        return api_error(str(exc), 429)
    except t212.T212Error as exc:
        return api_error(str(exc), 400)
    connections.save(sid, fields)
    return api_ok({"saved": True, "checked": checked})


def _put_t212(sid: str, fields: dict[str, str], confirmed: bool):
    kind = _T212[sid]
    found = t212.try_key(kind, fields["key"], fields["secret"])
    other = next(s for s in _T212 if s != sid)
    twin = connections.saved(other)
    if found["account"] and twin.get("account") == found["account"] or twin.get("key") == fields["key"]:
        return api_error(f"That key is for the account already connected as "
                         f"{connections.SERVICES[other].label}. Each account has its own key.", 400)
    shown = {k: found[k] for k in ("holdings", "total_value", "practice")}
    if found["looks_like"] and not confirmed:
        return api_ok({"saved": False, "looks_like": other, "matches": found["matches"], **shown})
    connections.save(sid, fields, env=found["env"], account=found["account"])
    return api_ok({"saved": True, "checked": True, **shown})


@bp.delete("/<sid>")
def delete_connection(sid: str):
    if sid not in connections.SERVICES:
        return api_error("unknown service", 404)
    if not connections.remove(sid):
        return api_error("There is no saved key to remove.", 404)
    return api_ok({"removed": sid})
