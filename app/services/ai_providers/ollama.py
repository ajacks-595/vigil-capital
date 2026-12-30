"""Models on the user's own Ollama server, so nothing leaves their network (except to
Ollama's cloud models, which are labelled)."""
from __future__ import annotations

import json
import time
from urllib.parse import urlsplit

from . import http
from .base import AIError, Model, Reply, joined, setting

NAME, LABEL, SENT_TO = "ollama", "Ollama", ""
EXTRA_PROMPT = ""

_LIST_SECONDS = 30              # how long a list of models, or a failure, is remembered
_CHARS_PER_TOKEN = 2.5          # low on purpose: the figures are mostly digits
_REPLY_TOKENS = 4096
_SIZES = tuple(16384 * 2 ** n for n in range(6))    # steps, as a new size reloads the model

_listed: dict[str, tuple[float, list[Model] | None]] = {}


def configured() -> bool:
    return bool(setting("OLLAMA_URL"))


def _server() -> str:
    url = setting("OLLAMA_URL").rstrip("/").removesuffix("/api").removesuffix("/v1")
    try:
        parts = urlsplit(url)
        ok = (parts.scheme in ("http", "https") and parts.hostname and (parts.port or True)
              # After a ? or # the path added to it would be lost. A name and password in it
              # were never sent. (An empty fragment is "", so look for the sign itself.)
              and not {"?", "#"} & set(url) and parts.username is None)
    except ValueError:
        ok = False
    if not ok:
        raise AIError("Ollama's address should look like http://192.168.1.30:11434")
    return url


def _headers() -> dict[str, str]:
    key = setting("OLLAMA_API_KEY")
    return {"Authorization": f"Bearer {key}"} if key else {}


def _is_cloud(entry: dict) -> bool:
    name = entry["name"]
    return bool(entry.get("remote_host") or entry.get("remote_model")
                or name.endswith(("-cloud", ":cloud")) or urlsplit(_server()).hostname == "ollama.com")


def models() -> list[Model]:
    server, now = _server(), time.monotonic()
    when, found = _listed.get(server, (0.0, None))
    if not when or now - when > _LIST_SECONDS:
        try:
            tags = http.request_json("GET", f"{server}/api/tags", _headers(), timeout=3)
            found = [Model(NAME, t["name"], t["name"], False, "Ollama's cloud" if _is_cloud(t) else "")
                     for t in tags.get("models") or [] if t.get("name") and "embed" not in t["name"]]
        except (http.Unreachable, http.Refused):
            found = None
        _listed[server] = (now, found)
    if found is None:
        raise AIError("Ollama can't be reached. Check its address, and that it accepts "
                      "connections from other machines (OLLAMA_HOST=0.0.0.0).")
    if not found:
        raise AIError("Ollama has no models yet: run “ollama pull” with the one you want.")
    chosen = setting("OLLAMA_MODEL")
    if chosen:
        names = (chosen, f"{chosen}:latest")
        found = sorted(found, key=lambda m: m.name not in names)
    return found


def check() -> bool:
    _listed.pop(_server(), None)  # ask again: what it said before may be out of date
    return bool(models())


def _context(server: str, model: str, characters: int) -> int:
    """How much the model must be able to hold. Without this Ollama may use 4,096 tokens
    and silently drop the rest, so an answer would rest on half the figures."""
    need = int(characters / _CHARS_PER_TOKEN) + _REPLY_TOKENS
    info = http.request_json("POST", f"{server}/api/show", _headers(), {"model": model}, timeout=10)
    most = next((v for k, v in (info.get("model_info") or {}).items()
                 if k.endswith(".context_length") and isinstance(v, int)), _SIZES[-1])
    if need > most:
        raise AIError(f"“{model}” can't hold this chat ({most:,} tokens at most, about {need:,} "
                      "needed). Start a new chat, or choose a model with a longer context.")
    return min(most, next((s for s in _SIZES if s >= need), most))


def converse(chat: dict, messages: list[dict]):
    server = _server()
    sent = [{"role": "system", "content": chat["system"]},
            *({"role": m["role"], "content": joined(m["content"])} for m in messages)]
    size = _context(server, chat["model"], sum(len(m["content"]) for m in sent))
    text: list[str] = []
    done = None
    for line in http.post_lines(f"{server}/api/chat", _headers(), {
            "model": chat["model"], "messages": sent, "stream": True, "options": {"num_ctx": size}}):
        if not line:
            if line is None:
                yield {"type": "ping"}
            continue
        try:
            event = json.loads(line)
        except ValueError as exc:
            raise http.Unreachable("a broken line") from exc
        if event.get("error"):
            raise http.Refused(200, event)
        piece = (event.get("message") or {}).get("content")
        if piece:
            text.append(piece)
            yield {"type": "text", "text": piece}
        if event.get("done"):
            done = event
    if done is None:
        raise http.Unreachable("the stream ended early")
    return Reply([{"type": "text", "text": "".join(text)}],
                 {k: done.get(k) for k in ("prompt_eval_count", "eval_count")},
                 "length" if done.get("done_reason") == "length" else "end")


def read(content: list[dict], sources: list[dict]) -> str:
    return joined(content)


def cost(model: str, usage: dict) -> dict:
    return {}


def explain(exc: Exception, chat: dict) -> str:
    if isinstance(exc, http.Unreachable):
        return "Ollama couldn't be reached, or stopped part way. Check that it is running."
    if not isinstance(exc, http.Refused):
        return ""
    if exc.status == 404:
        return f"Ollama doesn't have “{chat['model']}” any more. Start a new chat with another model."
    if exc.status in (401, 402, 403):
        return "Ollama refused: check its key and the account's credit."
    if "memory" in exc.detail.lower():
        return f"The Ollama server doesn't have enough memory for “{chat['model']}”. Try a smaller model."
    return "Ollama had a problem answering (see the server log)."
