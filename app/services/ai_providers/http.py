"""Streamed replies: from the services without a client library here (Google, Proton and
Ollama), and `with_pings` for the one with.

A model can think, or an Ollama without a graphics card can read, for minutes without
sending a byte. The page must still hear something, or a proxy closes it, and closing
the page must still stop the work. So a thread reads the reply into a queue, and the
request's own thread takes lines from it, yielding None when there is nothing yet.
"""
from __future__ import annotations

import contextlib
import ipaddress
import json
import queue
import socket
import ssl
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import AbstractContextManager
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from typing import Any
from urllib.parse import urlsplit

from .base import PING_SECONDS, AIError

_CONNECT_SECONDS = 10
_LIMIT_SECONDS = 14 * 60        # for a whole answer; a chat is freed after 15 minutes
_MAX_LINE = 8 * 1024 * 1024
_MAX_REPLY = 32 * 1024 * 1024
_END = object()


class Unreachable(Exception):
    """No connection, or it broke before the reply was complete."""


class Refused(Exception):
    """An error reply. `code` and `detail` are the service's own words: for the log and
    for deciding what to tell the user, never shown as they are."""

    def __init__(self, status: int, body: bytes | dict = b""):
        self.status, self.code, self.detail = status, "", ""
        try:
            data = body if isinstance(body, dict) else json.loads(body)
            error = data.get("error", data) if isinstance(data, dict) else data
            if isinstance(error, dict):
                self.code, self.detail = str(error.get("code") or ""), str(error.get("message") or "")
            else:
                self.detail = str(error)
        except ValueError:
            pass
        super().__init__(f"HTTP {status} {self.code}".strip())


class BlockedAddress(AIError):
    """The target resolves to a link-local address (e.g. cloud metadata)."""


def _is_link_local(addr: str) -> bool:
    ip = ipaddress.ip_address(addr.split("%")[0])
    return (getattr(ip, "ipv4_mapped", None) or ip).is_link_local


def _connect_safe(host: str, port: int, timeout: float) -> socket.socket:
    """Resolve `host` once, refuse link-local addresses, and connect to the
    validated IP directly (no second DNS lookup / TOCTOU window)."""
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    for *_, sockaddr in infos:
        if _is_link_local(str(sockaddr[0])):
            raise BlockedAddress("That address isn't allowed.")
    last_err: OSError | None = None
    for family, socktype, proto, _, sockaddr in infos:
        sock = socket.socket(family, socktype, proto)
        try:
            sock.settimeout(timeout)
            sock.connect(sockaddr)
            return sock
        except OSError as exc:
            sock.close()
            last_err = exc
    raise last_err or OSError("could not connect")


class _SafeHTTPConnection(HTTPConnection):
    def connect(self) -> None:
        self.sock = _connect_safe(self.host, self.port, self.timeout or _CONNECT_SECONDS)


class _SafeHTTPSConnection(HTTPSConnection):
    def __init__(self, host: str, port: int | None = None, *, timeout: float,
                 context: ssl.SSLContext):
        super().__init__(host, port, timeout=timeout, context=context)
        self._ssl_context = context

    def connect(self) -> None:
        sock = _connect_safe(self.host, self.port, self.timeout or _CONNECT_SECONDS)
        try:
            self.sock = self._ssl_context.wrap_socket(sock, server_hostname=self.host)
        except Exception:
            sock.close()
            raise


def _connection(url: str, timeout: float) -> tuple[HTTPConnection, str]:
    parts = urlsplit(url)
    path = parts.path + (f"?{parts.query}" if parts.query else "")
    if parts.scheme == "https":
        return _SafeHTTPSConnection(parts.hostname or "", parts.port, timeout=timeout,
                                    context=ssl.create_default_context()), path
    return _SafeHTTPConnection(parts.hostname or "", parts.port, timeout=timeout), path


def _headers(headers: dict[str, str]) -> dict[str, str]:
    return {"Content-Type": "application/json", "User-Agent": "python-http", **headers}


def request_json(method: str, url: str, headers: dict[str, str], body: dict | None = None,
                 *, timeout: float = 5) -> dict:
    """One short request for a JSON object."""
    conn, path = _connection(url, timeout)
    try:
        conn.request(method, path, json.dumps(body) if body is not None else None, _headers(headers))
        response = conn.getresponse()
        data = response.read(_MAX_LINE)
        if response.status != 200:
            raise Refused(response.status, data)
        parsed = json.loads(data)
        if not isinstance(parsed, dict):
            raise Unreachable("the reply isn't a JSON object")
        return parsed
    except (OSError, HTTPException, ValueError) as exc:
        raise Unreachable(type(exc).__name__) from exc
    finally:
        conn.close()


class _Call:
    def __init__(self, url: str, headers: dict[str, str], body: dict):
        self.url, self.headers, self.body = url, _headers(headers), json.dumps(body)
        self.lines: queue.Queue = queue.Queue()
        self.sock: socket.socket | None = None
        self.closed = False

    def run(self) -> None:
        conn = None
        try:
            conn, path = _connection(self.url, _CONNECT_SECONDS)
            conn.connect()
            self.sock = conn.sock
            conn.sock.settimeout(_LIMIT_SECONDS)
            if self.closed:
                return
            conn.request("POST", path, self.body, self.headers)
            response = conn.getresponse()
            if response.status != 200:
                raise Refused(response.status, response.read(65536))
            size = 0
            while line := response.readline(_MAX_LINE + 1):
                size += len(line)
                if len(line) > _MAX_LINE or size > _MAX_REPLY:
                    raise Unreachable("the reply is too long")
                self.lines.put(line.decode("utf-8", "replace").rstrip("\r\n"))
            self.lines.put(_END)
        except (OSError, HTTPException) as exc:
            self.lines.put(Unreachable(type(exc).__name__))
        except Exception as exc:  # noqa: BLE001 - raised again in the request's thread
            self.lines.put(exc)
        finally:
            if conn is not None:
                conn.close()

    def close(self) -> None:
        """Closing alone wouldn't wake a thread that is reading; shutting down does, and
        tells the other end to stop working."""
        self.closed = True
        if self.sock is not None:
            with contextlib.suppress(OSError, ValueError):
                self.sock.shutdown(socket.SHUT_RDWR)


def with_pings(open_events: Callable[[], AbstractContextManager[Iterable[Any]]]) -> Iterator[Any]:
    """The events of a service's own library, and None whenever it has been quiet for a
    while. They are read on a thread, as the library only returns when one arrives."""
    items: queue.Queue = queue.Queue()
    stopped = threading.Event()

    def read() -> None:
        try:
            with open_events() as events:  # leaving this closes the connection
                for event in events:
                    if stopped.is_set():
                        return
                    items.put(event)
            items.put(_END)
        except Exception as exc:  # noqa: BLE001 - raised again in the request's thread
            items.put(exc)

    threading.Thread(target=read, name="ai-reply", daemon=True).start()
    end = time.monotonic() + _LIMIT_SECONDS
    try:
        while True:
            if time.monotonic() > end:
                raise AIError("The answer took too long and was stopped.")
            try:
                item = items.get(timeout=PING_SECONDS)
            except queue.Empty:
                yield None
                continue
            if item is _END:
                return
            if isinstance(item, Exception):
                raise item
            yield item
    finally:
        stopped.set()


def post_lines(url: str, headers: dict[str, str], body: dict) -> Iterator[str | None]:
    """The lines of a streamed reply, and None whenever it has been quiet for a while."""
    call = _Call(url, headers, body)
    threading.Thread(target=call.run, name="ai-reply", daemon=True).start()
    end = time.monotonic() + _LIMIT_SECONDS
    try:
        while True:
            if time.monotonic() > end:
                raise AIError("The answer took too long and was stopped.")
            try:
                item = call.lines.get(timeout=PING_SECONDS)
            except queue.Empty:
                yield None
                continue
            if item is _END:
                return
            if isinstance(item, BaseException):
                raise item
            yield item
    finally:
        call.close()


def sse_data(lines: Iterator[str | None]) -> Iterator[dict | None]:
    """The JSON in the "data:" lines of an event stream, and None when it is quiet."""
    for line in lines:
        if line is None:
            yield None
        elif line.startswith("data:"):
            payload = line[5:].strip()
            if not payload or payload == "[DONE]":
                continue
            try:
                data = json.loads(payload)
            except ValueError as exc:
                raise Unreachable("a broken event") from exc
            if isinstance(data, dict):
                yield data
