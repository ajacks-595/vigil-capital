"""Claude, through Anthropic's own library."""
from __future__ import annotations

from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from . import http
from .base import AIError, Model, Reply, add_source, setting, with_choice

if TYPE_CHECKING:
    import anthropic

NAME, LABEL, SENT_TO = "anthropic", "Claude", "Anthropic"
EXTRA_PROMPT = ""

_MAX_TOKENS = 32_000        # includes the model's reasoning

WEB_SEARCH = {
    "type": "web_search_20260318", "name": "web_search", "max_uses": 5,
    "allowed_callers": ["direct"],  # plain searches: no code is run on the results
    "user_location": {"type": "approximate", "country": "GB", "timezone": "Europe/London"},
}

# If a safety check declines a question, the API retries it on another model.
_FALLBACK_BETA = "server-side-fallback-2026-07-01"
_FALLBACK_MODELS = ("claude-opus-5", "claude-sonnet-5-5", "claude-sonnet-5-6", "claude-fable-5")

# US dollars per million tokens: input, output, cache read, cache write. For the
# "about $0.04" beside an answer; a model not listed shows no cost.
_PRICES = {
    "claude-opus-5-6": (4.0, 20.0, 0.20, 5.0),
    "claude-opus-5-5": (4.0, 20.0, 0.20, 5.0),
    "claude-sonnet-5-6": (2.0, 10.0, 0.10, 2.5),
    "claude-sonnet-5-5": (2.0, 10.0, 0.10, 2.5),
}
_SEARCH_PRICE = 0.01

_STOPS = {"refusal": "refused", "pause_turn": "paused", "max_tokens": "length"}


def configured() -> bool:
    return bool(setting("ANTHROPIC_API_KEY"))


def models() -> list[Model]:
    known = [Model(NAME, "claude-opus-5-6", "Claude Opus 5.6", True, SENT_TO),
             Model(NAME, "claude-sonnet-5-6", "Claude Sonnet 5.6", True, SENT_TO)]
    return with_choice(known, setting("AI_MODEL"), provider=NAME, web=True, sent_to=SENT_TO)


def _client() -> anthropic.Anthropic:
    import anthropic  # here, so the app needs neither the time nor the memory without it
    return anthropic.Anthropic(
        api_key=setting("ANTHROPIC_API_KEY"),
        timeout=anthropic.Timeout(600.0, connect=10.0))


def check() -> bool:
    import anthropic
    try:
        _client().with_options(timeout=15, max_retries=1).models.list(limit=1)
    except anthropic.APIError as exc:
        raise AIError(explain(exc, {"model": ""}) or "Anthropic couldn't check the key.") from exc
    return True


def converse(chat: dict, messages: list[dict[str, Any]]):
    extra: dict[str, Any] = {}
    if chat["web"]:
        extra["tools"] = [WEB_SEARCH]
    if chat["model"].startswith(_FALLBACK_MODELS):
        extra["betas"], extra["fallbacks"] = [_FALLBACK_BETA], "default"
    client = _client()  # here, as the thread that reads has no app to ask for the key
    opened: list[Any] = []

    @contextmanager
    def stream():
        with client.beta.messages.stream(
            model=chat["model"], max_tokens=_MAX_TOKENS, system=chat["system"],
            messages=messages,  # type: ignore[arg-type]
            thinking={"type": "adaptive"}, output_config={"effort": "medium"},
            cache_control={"type": "ephemeral"}, **extra,
        ) as events:
            opened.append(events)
            yield events

    for event in http.with_pings(stream):
        if event is None:
            yield {"type": "ping"}
        elif event.type == "text":
            yield {"type": "text", "text": event.text}
        elif event.type == "content_block_start" and event.content_block.type == "server_tool_use":
            yield {"type": "status", "text": "Searching the web"}
    final = opened[0].get_final_message()
    return Reply([b.to_dict(mode="json") for b in final.content], _usage(final),
                 _STOPS.get(final.stop_reason or "", "end"))


def _usage(message) -> dict:
    u = message.usage
    searches = getattr(u, "server_tool_use", None)
    return {
        "model": message.model,
        **{k: getattr(u, k, None) for k in (
            "input_tokens", "output_tokens", "cache_read_input_tokens",
            "cache_creation_input_tokens")},
        "web_searches": getattr(searches, "web_search_requests", 0) or 0}


def read(content: list[dict], sources: list[dict]) -> str:
    """A sentence with a web source is followed by a marker, [^1], that points into
    `sources` (filled in as they are met)."""
    parts, paused = [], False
    for block in content:
        if block.get("type") != "text":
            paused = paused or (bool(parts) and block.get("type") == "server_tool_use")
            continue
        if paused and block.get("text"):  # what follows a search is a new paragraph
            parts.append("\n\n")
            paused = False
        parts.append(block.get("text") or "")
        for c in block.get("citations") or []:
            if not c.get("url"):
                continue
            marker = f"[^{add_source(sources, c['url'], c.get('title'))}]"
            if not parts[-1].endswith(marker):
                parts.append(marker)
    return "".join(parts)


def cost(model: str, usage: dict) -> dict:
    price = _PRICES.get(model)
    if not price:
        return {}
    tokens = [usage.get(k) or 0 for k in (
        "input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")]
    return {"cost_usd": round(sum(t * p for t, p in zip(tokens, price, strict=True)) / 1e6
                              + (usage.get("web_searches") or 0) * _SEARCH_PRICE, 4)}


def explain(exc: Exception, chat: dict) -> str:
    import anthropic
    if isinstance(exc, anthropic.AuthenticationError):
        return "Anthropic rejected the API key. Check it under Settings, Connections."
    if isinstance(exc, anthropic.PermissionDeniedError):
        return "This API key isn't allowed to use the model."
    if isinstance(exc, anthropic.NotFoundError):
        return f"The model “{chat['model']}” isn't available. Check AI_MODEL."
    if isinstance(exc, anthropic.RateLimitError):
        return "Anthropic's rate limit was reached. Try again in a minute."
    if isinstance(exc, anthropic.BadRequestError):
        text = str(exc).lower()
        if "credit balance" in text:
            return "The Anthropic account is out of credit. Add some in the Claude Console."
        if "web search" in text and "enabled" in text:
            return "Web search is turned off for this Anthropic account. Untick it and ask again."
        return "Anthropic refused the request (see the server log). A new chat may help."
    if isinstance(exc, anthropic.APIConnectionError):  # includes timeouts
        return "Anthropic couldn't be reached. Check the connection and try again."
    if isinstance(exc, anthropic.APIStatusError):
        return "Anthropic had a problem answering. Try again shortly."
    return ""
