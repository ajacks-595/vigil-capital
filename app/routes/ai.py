"""The Ask tab: conversations about the portfolio (see services/ai.py)."""
from __future__ import annotations

import json

from flask import Blueprint, Response, request, stream_with_context

from .. import repository as repo
from ..services import ai, ai_providers
from .api import api_error, api_ok

bp = Blueprint("ai", __name__, url_prefix="/api/ai")


@bp.get("")
def status():
    models, problems = ai_providers.available()
    return api_ok({"configured": bool(ai_providers.configured()),
                   "models": [m.as_dict() for m in models], "problems": problems,
                   "chats": repo.list_ai_chats()})


@bp.get("/chats/<int:chat_id>")
def get_chat(chat_id: int):
    chat = ai.view_chat(chat_id)
    return api_ok(chat) if chat else api_error("chat not found", 404)


@bp.delete("/chats/<int:chat_id>")
def delete_chat(chat_id: int):
    if not repo.delete_ai_chat(chat_id):
        return api_error("chat not found", 404)
    return api_ok({"deleted": chat_id})


# Google's links are HTML and styles from outside. The sandbox gives them no scripts, no
# access to this site and no cookies; all they can do is open a page in a new tab.
_FRAME_CSP = ("default-src 'none'; style-src 'unsafe-inline'; img-src data:; "
              "form-action 'none'; frame-ancestors 'self'; "
              "sandbox allow-popups allow-popups-to-escape-sandbox")


@bp.get("/suggestions/<int:message_id>")
def suggestions(message_id: int):
    """The search links Google's terms require with an answer that used its search."""
    html = ai.suggestions(message_id)
    if not html:
        return api_error("nothing to show", 404)
    page = ('<!doctype html><meta charset="utf-8"><title>Google Search</title>'
            f'<base target="_blank"><style>body{{margin:0}}</style>{html}')
    return Response(page, mimetype="text/html", headers={
        "Content-Security-Policy": _FRAME_CSP, "X-Frame-Options": "SAMEORIGIN"})


@bp.post("/ask")
def ask():
    """`{message, chat_id?, web?, model?}`. Answers with a stream of server-sent events, or
    with the usual JSON envelope if the question can't be put at all."""
    p = request.get_json(silent=True)
    p = p if isinstance(p, dict) else {}
    message = p.get("message")
    if not isinstance(message, str) or not message.strip():
        return api_error("type a question first")
    if len(message) > ai.MAX_QUESTION:
        return api_error(f"keep the question under {ai.MAX_QUESTION} characters")
    chat_id, web = p.get("chat_id"), p.get("web", True)
    if chat_id is not None and (isinstance(chat_id, bool) or not isinstance(chat_id, int)
                                or not 0 < chat_id < 2 ** 63):
        return api_error("chat_id must be a number")
    if not isinstance(web, bool):
        return api_error("web must be true or false")
    model = p.get("model")
    if model is not None and not isinstance(model, str):
        return api_error("model must be one of the listed ids")
    try:
        events = ai.ask(message.strip(), chat_id=chat_id, web=web, model=model)
    except ai.AIError as exc:
        return api_error(str(exc), 400)

    def body():
        for event in events:
            yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
    return Response(stream_with_context(body()), mimetype="text/event-stream",
                    headers={"X-Accel-Buffering": "no"})
