"""Gemini, through Google's Interactions API (wire format as in google-genai 3.12.0).

`store` is off, so Google doesn't keep the conversation; in return each question must
send back every earlier step exactly as it came, reasoning signatures included.
"""
from __future__ import annotations

from . import http
from .base import AIError, Model, Reply, add_source, setting, with_choice

NAME, LABEL, SENT_TO = "gemini", "Gemini", "Google"
EXTRA_PROMPT = ""

BASE_URL = "https://generativelanguage.googleapis.com"
_REVISION = "2026-05-20"

# US dollars per million tokens: input, output (reasoning included), cached input.
# Searches aren't counted: the first 5,000 a month are free.
_PRICES = {"gemini-4-carbon": (4.0, 20.0, 0.20), "gemini-helium": (1.5, 7.5, 0.075)}

_BLOCKED = ("safety", "prohibited_content", "content_blocked", "recitation", "blocklist")


def configured() -> bool:
    return bool(setting("GEMINI_API_KEY"))


def models() -> list[Model]:
    known = [Model(NAME, "gemini-4-carbon", "Gemini 4 Carbon", True, SENT_TO),
             Model(NAME, "gemini-helium", "Gemini Helium", True, SENT_TO)]
    return with_choice(known, setting("GEMINI_MODEL"), provider=NAME, web=True, sent_to=SENT_TO)


def check() -> bool:
    try:
        http.request_json("GET", f"{BASE_URL}/v1beta/models?pageSize=1",
                          {"x-goog-api-key": setting("GEMINI_API_KEY")}, timeout=15)
    except (http.Refused, http.Unreachable) as exc:
        raise AIError(explain(exc, {"model": ""})) from exc
    return True


def _steps(messages: list[dict]) -> list[dict]:
    steps: list[dict] = []
    for m in messages:
        if m["role"] == "user":
            steps.append({"type": "user_input", "content": m["content"]})
        else:
            steps.extend(m["content"])
    return steps


def converse(chat: dict, messages: list[dict]):
    body = {
        "model": chat["model"], "system_instruction": chat["system"], "input": _steps(messages),
        "stream": True, "store": False,
        "generation_config": {"thinking_level": "medium", "thinking_summaries": "none"}}
    if chat["web"]:
        body["tools"] = [{"type": "google_search"}]
    lines = http.post_lines(f"{BASE_URL}/v1beta/interactions?alt=sse", {
        "x-goog-api-key": setting("GEMINI_API_KEY"), "Api-Revision": _REVISION}, body)
    steps: dict[int, dict] = {}
    done = None
    for event in http.sse_data(lines):
        if event is None:
            yield {"type": "ping"}
            continue
        kind = event.get("event_type")
        if kind == "step.start":
            steps[event["index"]] = event["step"]
            if event["step"].get("type") == "google_search_call":
                yield {"type": "status", "text": "Searching the web"}
        elif kind == "step.delta":
            text = _add(steps.setdefault(event["index"], {"type": "model_output"}), event["delta"])
            if text:
                yield {"type": "text", "text": text}
        elif kind == "error":
            raise http.Refused(200, event)
        elif kind == "interaction.completed":
            done = event.get("interaction") or {}
    if done is None:
        raise http.Unreachable("the stream ended early")
    status = done.get("status")
    content = [steps[i] for i in sorted(steps)]
    if status not in ("completed", "incomplete", "requires_continuation"):
        raise http.Refused(200, {"error": {"code": status, "message": "the interaction ended"}})
    usage = done.get("usage") or {}
    return Reply(content, {k: usage.get(k) for k in (
        "total_input_tokens", "total_cached_tokens", "total_output_tokens", "total_thought_tokens")},
        "end" if status == "completed" else "length")


def _add(step: dict, delta: dict) -> str:
    """Put one piece into the step it belongs to; returns new text for the page."""
    kind = delta.get("type")
    if kind in ("text", "text_annotation_delta"):
        parts = step.setdefault("content", [])
        if not parts or parts[-1].get("type") != "text":
            parts.append({"type": "text", "text": ""})
        if kind == "text":
            parts[-1]["text"] = parts[-1].get("text", "") + delta["text"]
            return delta["text"]
        parts[-1]["annotations"] = [*(parts[-1].get("annotations") or []),
                                    *(delta.get("annotations") or [])]
    elif kind == "thought_summary":
        step.setdefault("summary", []).append(delta.get("content"))
    elif kind == "thought_signature":
        _sign(step, delta)
    elif kind in ("google_search_call", "google_search_result"):
        step.update({k: v for k, v in delta.items() if k not in ("type", "signature")})
        _sign(step, delta)
    return ""


def _sign(step: dict, delta: dict) -> None:
    """A signature may come whole, in pieces, or again after the step already had it."""
    new, old = delta.get("signature") or "", step.get("signature") or ""
    if new:
        step["signature"] = new if new.startswith(old) else old + new


def read(content: list[dict], sources: list[dict]) -> str:
    paragraphs = [""]
    for step in content:
        if step.get("type") != "model_output":  # what follows a search is a new paragraph
            paragraphs.append("")
            continue
        for part in step.get("content") or []:
            if part.get("type") == "text":
                paragraphs[-1] += _with_markers(part, sources)
    return "\n\n".join(filter(None, paragraphs))


def _with_markers(part: dict, sources: list[dict]) -> str:
    """The text with a marker, [^1], after each passage that has a web source. Positions
    are in bytes; one inside a word moves to the end of it."""
    text = part.get("text") or ""
    raw = text.encode()
    at: dict[int, list[str]] = {}
    for a in part.get("annotations") or []:
        if a.get("type") != "url_citation" or not a.get("url"):
            continue
        end = a.get("end_index")
        end = len(raw) if not isinstance(end, int) else max(0, min(end, len(raw)))
        place = len(raw[:end].decode("utf-8", "ignore"))
        while 0 < place < len(text) and text[place - 1].isalnum() and text[place].isalnum():
            place += 1
        marker = f"[^{add_source(sources, a['url'], a.get('title'))}]"
        if marker not in at.setdefault(place, []):
            at[place].append(marker)
    for place in sorted(at, reverse=True):
        text = text[:place] + "".join(at[place]) + text[place:]
    return text


def suggestions(content: list[dict]) -> str:
    """The "Search on Google" links that Google's terms require beside an answer that
    used its search. They are HTML: only ever shown in a sandboxed frame."""
    return "".join(
        r.get("search_suggestions") or ""
        for step in content if step.get("type") == "google_search_result"
        for r in step.get("result") or [] if isinstance(r, dict))


def cost(model: str, usage: dict) -> dict:
    price = _PRICES.get(model)
    if not price or usage.get("total_input_tokens") is None:
        return {}
    cached = usage.get("total_cached_tokens") or 0
    written = (usage.get("total_output_tokens") or 0) + (usage.get("total_thought_tokens") or 0)
    return {"cost_usd": round((max(0, usage["total_input_tokens"] - cached) * price[0]
                               + written * price[1] + cached * price[2]) / 1e6, 4)}


def explain(exc: Exception, chat: dict) -> str:
    if isinstance(exc, http.Unreachable):
        return "Google couldn't be reached, or the connection broke. Try again."
    if not isinstance(exc, http.Refused):
        return ""
    if exc.code in _BLOCKED:
        return "Gemini declined to answer that. Try asking it differently."
    if exc.status == 401 or "api key" in exc.detail.lower():
        return "Google rejected the API key. Check it under Settings, Connections."
    if exc.status == 403:
        return "This Google key isn't allowed to do that. Check that billing is on for its project."
    if exc.status == 404:
        return f"The model “{chat['model']}” isn't available. Check GEMINI_MODEL."
    if exc.status == 429 or exc.code in ("rate_limit_exceeded", "quota_exceeded", "too_many_requests"):
        return ("Google's limit was reached. Try again in a minute; if it carries on, check "
                "the key's quota and billing.")
    if exc.status == 400:
        return "Google refused the request (see the server log). A new chat may help."
    return "Google had a problem answering. Try again shortly."
