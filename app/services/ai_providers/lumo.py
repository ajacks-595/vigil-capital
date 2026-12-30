"""Lumo, through Proton's API. It follows OpenAI's format, with its own tools and events
(as in Proton's published client, ProtonMail/WebClients packages/lumo-api-client)."""
from __future__ import annotations

import json

from . import http
from .base import AIError, Model, Reply, add_source, joined, setting, with_choice

NAME, LABEL, SENT_TO = "lumo", "Lumo", "Proton"
EXTRA_PROMPT = "\n- When you use a web page, link to it in the text."

BASE_URL = "https://lumo-api.proton.me/v1"
_MAX_SOURCES = 10

# Lumo credits per million tokens: input, output, cached input.
_PRICES = {"lumo-max": (1.5, 5.0, 0.3), "lumo-lite": (0.25, 1.0, 0.03)}

# Proton says not every model takes every setting, so a 400 is tried again without them.
_OPTIONAL = {"reasoning_effort": "high", "stream_options": {"include_usage": True}}


def configured() -> bool:
    return bool(setting("LUMO_API_KEY"))


def models() -> list[Model]:
    known = [Model(NAME, "lumo-max", "Lumo Max", True, SENT_TO),
             Model(NAME, "lumo-lite", "Lumo Lite", True, SENT_TO)]
    return with_choice(known, setting("LUMO_MODEL"), provider=NAME, web=True, sent_to=SENT_TO)


def check() -> bool:
    """Proton documents this request, but not that it refuses a wrong key: only a refusal
    says anything."""
    try:
        http.request_json("GET", f"{BASE_URL}/models",
                          {"Authorization": f"Bearer {setting('LUMO_API_KEY')}"}, timeout=15)
    except http.Unreachable as exc:
        raise AIError(explain(exc, {"model": ""})) from exc
    except http.Refused as exc:
        if exc.status in (401, 402, 403):
            raise AIError(explain(exc, {"model": ""})) from exc
    return False


def _events(body: dict):
    headers = {"Authorization": f"Bearer {setting('LUMO_API_KEY')}"}
    url = f"{BASE_URL}/chat/completions"
    try:
        yield from http.sse_data(http.post_lines(url, headers, {**body, **_OPTIONAL}))
    except http.Refused as exc:
        if exc.status != 400 or exc.code == "context_length_exceeded":
            raise
        yield from http.sse_data(http.post_lines(url, headers, body))


def converse(chat: dict, messages: list[dict]):
    body: dict = {
        "model": chat["model"], "stream": True,
        "messages": [{"role": "system", "content": chat["system"]},
                     *({"role": m["role"], "content": joined(m["content"])} for m in messages)]}
    if chat["web"]:
        body["tools"] = [{"name": "web_search"}]
    text, stop, usage = [], None, {}
    paused = False
    pages: list[dict] = []
    for event in _events(body):
        if event is None:
            yield {"type": "ping"}
            continue
        if event.get("error"):
            raise http.Refused(200, event)
        if event.get("object") == "chat.tool_call":
            paused = bool(text)
            yield {"type": "status", "text": "Searching the web"}
        elif event.get("object") == "chat.tool_result":
            _add_pages(pages, event.get("tool_result") or {})
        usage = event.get("usage") or usage
        for choice in (event.get("choices") or [])[:1]:
            delta = choice.get("delta") or {}
            if delta.get("content") and (delta.get("target") or event.get("target") or "message") == "message":
                if paused:  # what follows a search is a new paragraph
                    text.append("\n\n")
                    paused = False
                text.append(delta["content"])
                yield {"type": "text", "text": delta["content"]}
            stop = choice.get("finish_reason") or stop
    if stop is None:
        raise http.Unreachable("the stream ended early")
    if stop == "content_filter":
        return Reply([], {}, "refused")
    content: list[dict] = [{"type": "text", "text": "".join(text)}]
    if pages:
        content.append({"type": "sources", "pages": pages[:_MAX_SOURCES]})
    details = usage.get("prompt_tokens_details") or {}
    return Reply(content, {
        "prompt_tokens": usage.get("prompt_tokens"), "completion_tokens": usage.get("completion_tokens"),
        "cached_tokens": details.get("cached_tokens")}, "length" if stop == "length" else "end")


def _add_pages(pages: list[dict], result: dict) -> None:
    """The web pages in a search result, which comes as JSON in a string."""
    try:
        found = json.loads(result.get("content") or "{}")
    except ValueError:
        return
    for item in (found.get("results") if isinstance(found, dict) else None) or []:
        if isinstance(item, dict) and isinstance(item.get("url"), str):
            add_source(pages, item["url"], str(item.get("title") or ""))


def read(content: list[dict], sources: list[dict]) -> str:
    for block in content:
        for page in block.get("pages") or []:
            add_source(sources, page["url"], page["title"])
    return joined(content)


def cost(model: str, usage: dict) -> dict:
    price = _PRICES.get(model)
    if not price or usage.get("prompt_tokens") is None:
        return {}
    cached = usage.get("cached_tokens") or 0
    return {"cost_credits": round((max(0, usage["prompt_tokens"] - cached) * price[0]
                                   + (usage.get("completion_tokens") or 0) * price[1]
                                   + cached * price[2]) / 1e6, 4)}


def explain(exc: Exception, chat: dict) -> str:
    if isinstance(exc, http.Unreachable):
        return "Proton couldn't be reached, or the connection broke. Try again."
    if not isinstance(exc, http.Refused):
        return ""
    if exc.code == "context_length_exceeded":
        return "This chat is too long for the model. Start a new one."
    if exc.status == 401:
        return "Proton rejected the API key. Check it under Settings, Connections."
    if exc.status in (402, 403):
        return "Proton refused: check that your plan includes the Lumo API and that it has credits."
    if exc.status == 404:
        return f"The model “{chat['model']}” isn't available. Check LUMO_MODEL."
    if exc.status == 429:
        return "Proton's limit was reached. Try again in a minute, or check your Lumo credits."
    if exc.status == 400:
        return "Proton refused the request (see the server log). A new chat may help."
    return "Lumo had a problem answering. Try again shortly."
