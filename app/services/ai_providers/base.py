"""What every AI service has in common (see services/ai.py).

A service is a module with:

- `NAME`, `LABEL`, `SENT_TO`: its id, its name, and whose computers read the question.
- `EXTRA_PROMPT`: added to the instructions of a chat with it ("" for none).
- `configured()`: whether it has been set up, on the page or in the environment.
- `check()`: try the key without spending anything. True if it works, False if there is no
  way to tell; an `AIError` says what is wrong.
- `models()`: what can be chosen for a new chat, best first.
- `converse(chat, messages)`: a generator of events that returns a `Reply`.
- `read(content, sources)`: the readable text of a stored answer.
- `cost(model, usage)`: `{"cost_usd": x}`, `{"cost_credits": x}` or `{}`.
- `explain(exc, chat)`: a sentence for the user about a failure.

None of them is ever given a tool that touches Vigil.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass

from .. import connections

PING_SECONDS = 10  # keeps proxies from closing a quiet connection


class AIError(RuntimeError):
    """Something to show the user. Never contains a key or raw upstream text."""


@dataclass(frozen=True)
class Model:
    provider: str
    name: str
    label: str
    web: bool       # can search the web
    sent_to: str    # who reads the question; "" when it stays on the user's network

    def as_dict(self) -> dict:
        return {"id": f"{self.provider}:{self.name}", **asdict(self)}


@dataclass
class Reply:
    content: list[dict]     # stored, and sent back, exactly as it is here
    usage: dict
    stop: str = "end"       # "end", "length" (cut short), "refused" or "paused"


def setting(name: str) -> str:
    return connections.value(name)


def with_choice(models: list[Model], chosen: str, **new) -> list[Model]:
    """`models` with the one named in the settings file first, added if it is new."""
    if not chosen:
        return models
    first = next((m for m in models if m.name == chosen), None)
    first = first or Model(name=chosen, label=chosen, **new)
    return [first, *(m for m in models if m is not first)]


def joined(content: list[dict]) -> str:
    """The text of a stored message: a question's figures and the question itself."""
    return "\n\n".join(b["text"] for b in content if b.get("type") == "text" and b.get("text"))


def add_source(sources: list[dict], url: str, title: str | None) -> int:
    """The number of a web page in `sources`, counted from 1, adding it if it is new."""
    for i, s in enumerate(sources):
        if s["url"] == url:
            return i + 1
    sources.append({"url": url, "title": title or url})
    return len(sources)
