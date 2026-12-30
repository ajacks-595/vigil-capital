"""Run independent per-ticker work concurrently.

A cold-cache page load makes several Yahoo calls per ticker; done one ticker at
a time that is seconds of pure network wait. Each task here runs inside its own
Flask app context, so it gets its own SQLite connection (a connection must not
be shared across threads) that is closed when the task finishes.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from typing import TypeVar

from flask import current_app, has_app_context

T = TypeVar("T")
R = TypeVar("R")

# Gentle on Yahoo: a 5-10 holding book completes in two or three rounds.
MAX_WORKERS = 4


def map_in_app_context(fn: Callable[[T], R], items: Iterable[T],
                       needs_io: Callable[[T], bool] | None = None) -> list[R]:
    """`[fn(x) for x in items]`, with the items that `needs_io` (default: all)
    run on a small thread pool. Cache hits run inline: spinning up threads and
    DB connections for them costs more than it saves. Order is preserved and
    the first exception (if any) propagates, as with the builtin map."""
    items = list(items)
    slow = [i for i, it in enumerate(items) if needs_io is None or needs_io(it)]
    if len(slow) <= 1 or not has_app_context():
        return [fn(it) for it in items]
    app = current_app._get_current_object()  # type: ignore[attr-defined]

    def run(it: T) -> R:
        with app.app_context():
            return fn(it)

    results: list = [None] * len(items)
    with ThreadPoolExecutor(max_workers=min(MAX_WORKERS, len(slow))) as pool:
        futures = {i: pool.submit(run, items[i]) for i in slow}
        for i, it in enumerate(items):
            if i not in futures:
                results[i] = fn(it)
        for i, fut in futures.items():
            results[i] = fut.result()
    return results
