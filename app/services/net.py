"""Connections to an address the user typed in: a webhook, or their own Ollama.

Private addresses are fine, as a home server has one. Link-local ones never are: cloud
servers keep their own credentials there. The name is looked up once, and the connection
goes to the very address that was checked, so a name that answers differently the second
time gains nothing. (Found and first fixed by JameZUK, pull request 7.)
"""
from __future__ import annotations

import contextlib
import ipaddress
import socket

# Where clouds keep credentials at an address that isn't link-local: Amazon's over IPv6,
# and Alibaba's, which is a single one because VPNs such as Tailscale use those around it.
_CREDENTIALS = [ipaddress.ip_network(n) for n in ("fd00:ec2::/32", "100.100.100.200/32")]


class BlockedAddress(Exception):
    """The address isn't one to connect to."""


def _blocked(address: str) -> bool:
    ip = ipaddress.ip_address(address.split("%")[0])
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return ip.is_link_local or any(ip in network for network in _CREDENTIALS)


def resolve(host: str, port: int) -> list[tuple]:
    """What `host` stands for, as `socket.getaddrinfo` has it. Raises BlockedAddress if any
    of it is blocked, and OSError if there is no such name."""
    # An address first as it stands: looking it up fails if it names a network card that
    # isn't here, and that must not read as "no such name" when a proxy is to connect.
    with contextlib.suppress(ValueError):
        if _blocked(host):
            raise BlockedAddress("that address isn't allowed")
    found = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    if any(_blocked(str(sockaddr[0])) for *_, sockaddr in found):
        raise BlockedAddress("that address isn't allowed")
    return found


def connect(host: str, port: int, timeout: float | None) -> socket.socket:
    """A connection to the first address of `host` that answers."""
    failure = OSError("no address to connect to")
    for family, kind, protocol, _, sockaddr in resolve(host, port):
        sock = socket.socket(family, kind, protocol)
        try:
            sock.settimeout(timeout)
            sock.connect(sockaddr)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            return sock
        except OSError as exc:
            sock.close()
            failure = exc
    raise failure
