"""Which address a request came from.

The socket peer, unless IRONWRIGHT_CLIENT_IP_HEADER names a header. Behind a proxy every
customer arrives from the proxy's address, so one person guessing passwords would use up
the sign-in limit for all of them. The operator names the header, and may name only one the
proxy in front always writes itself: anything a client can set, a client can use to get
around the limit. X-Forwarded-For is refused, because proxies append to what the client sent.

A request whose header is missing, repeated or not one address counts under the peer. That
is the shared bucket again, so a mistake here makes the limit tighter and never opens it.
"""
from __future__ import annotations

import ipaddress
import re

from starlette.datastructures import Headers
from starlette.types import Scope

from .config import setting

_NAME = re.compile(r"[a-z0-9-]{1,64}")
_APPENDED = frozenset({"x-forwarded-for", "forwarded"})


def header() -> str | None:
    name = (setting("CLIENT_IP_HEADER") or "").strip().lower()
    if not name:
        return None
    if not _NAME.fullmatch(name) or name in _APPENDED:
        raise ValueError("IRONWRIGHT_CLIENT_IP_HEADER must name one header the proxy in front always sets itself, "
                         f"such as x-real-ip, not {name!r}")
    return name


def of(scope: Scope) -> str:
    peer = scope["client"][0] if scope.get("client") else ""
    name = header()
    if name is None:
        return peer
    sent = Headers(scope=scope).getlist(name)
    if len(sent) != 1:
        return peer
    try:
        return _plain(ipaddress.ip_address(sent[0].strip()))
    except ValueError:
        return peer


def _plain(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> str:
    mapped = getattr(ip, "ipv4_mapped", None)
    return str(mapped or ip)


def bucket(scope: Scope) -> str:
    """The key a rate limit counts under. One IPv6 customer holds a whole /64 and can use a
    new address for every try, so those count together."""
    found = of(scope) or "unknown"
    try:
        found = _plain(ipaddress.ip_address(found))  # a dual stack socket shows IPv4 as ::ffff:
        ip = ipaddress.ip_address(found)
    except ValueError:
        return found
    return str(ipaddress.ip_network((ip.packed[:8] + bytes(8), 64))) if ip.version == 6 else found
