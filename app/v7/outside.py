"""Connections to addresses that users chose: only to the public internet.

A mail server or push address that somebody entered must not lead into the server's own network. The name is looked up
once, and the connection goes to exactly the address that was checked.
"""
from __future__ import annotations

import asyncio
from collections.abc import Iterable
import functools
import ipaddress
import socket
import time
from typing import Any
from urllib.request import getproxies

import httpcore
import httpx

_PUBLIC_IPV6 = ipaddress.ip_network("2000::/3")
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_TRIED_MOST = 3


class InsideAddress(Exception):
    """The address leads to this machine or into a network around it."""


@functools.lru_cache(maxsize=1)
def _own_ranges(_ten_minutes: int) -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
    """The public addresses this machine sits in. With IPv6 the devices next to it at home have public ones too."""
    found = []
    for family, somewhere, bits in ((socket.AF_INET, "192.0.2.1", 32), (socket.AF_INET6, "2000::1", 56)):
        try:
            with socket.socket(family, socket.SOCK_DGRAM) as probe:
                probe.connect((somewhere, 9))  # sends nothing, it only picks the way out
                found.append(ipaddress.ip_network((probe.getsockname()[0], bits), strict=False))
        except (OSError, ValueError):
            pass
    return tuple(found)


def is_outside(address: str) -> bool:
    ip = ipaddress.ip_address(address.partition("%")[0])
    if isinstance(ip, ipaddress.IPv6Address):
        carried = ip.ipv4_mapped or ip.sixtofour or (ip.teredo[1] if ip.teredo else None)
        if carried is None and ip in _NAT64:
            carried = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        if carried is not None:
            return is_outside(str(carried))
        if ip not in _PUBLIC_IPV6:
            return False
    if not ip.is_global or ip.is_multicast:
        return False
    return not any(ip.version == own.version and ip in own for own in _own_ranges(int(time.monotonic() // 600)))


def looks_inside(host: str) -> bool:
    """What can be told from the name alone, for an answer right when it is entered."""
    name = host.strip().rstrip(".").lower()
    try:
        return not is_outside(name.strip("[]"))
    except ValueError:
        return "." not in name or name.endswith((".local", ".lan", ".home", ".home.arpa", ".internal", ".localdomain", ".localhost"))


def addresses(host: str, port: int) -> list[str]:
    """The public addresses of a host, IPv4 first."""
    found = dict.fromkeys(
        str(info[4][0]) for info in sorted(socket.getaddrinfo(host, port, type=socket.SOCK_STREAM), key=lambda info: info[0] != socket.AF_INET)
    )
    public = [address for address in found if is_outside(address)]
    if not public:
        raise InsideAddress(f"{host} is not a public address")
    return public[:_TRIED_MOST]


def connect(host: str, port: int, timeout: float) -> socket.socket:
    trouble: OSError = OSError(f"{host} has no address")
    for address in addresses(host, port):
        try:
            return socket.create_connection((address, port), timeout)
        except OSError as exc:
            trouble = exc
    raise trouble


class _OutsideOnly(httpcore.AsyncNetworkBackend):
    def __init__(self) -> None:
        self._network = httpcore.AnyIOBackend()

    async def connect_tcp(
        self, host: str, port: int, timeout: float | None = None, local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        found = await asyncio.to_thread(addresses, host, port)
        trouble: Exception = httpcore.ConnectError(f"{host} has no address")
        for address in found:
            try:
                return await self._network.connect_tcp(
                    address, port, timeout=timeout and timeout / len(found), local_address=local_address, socket_options=socket_options
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                trouble = exc
        raise trouble

    async def sleep(self, seconds: float) -> None:
        await self._network.sleep(seconds)


class _OutsideTransport(httpx.AsyncHTTPTransport):
    def __init__(self, limits: httpx.Limits) -> None:
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=httpx.create_ssl_context(),
            max_connections=limits.max_connections,
            max_keepalive_connections=limits.max_keepalive_connections,
            keepalive_expiry=limits.keepalive_expiry,
            network_backend=_OutsideOnly(),
        )


def outside_transport(limits: httpx.Limits) -> httpx.AsyncBaseTransport | None:
    """For requests to addresses that users chose. Behind a proxy (None) it is the proxy that connects."""
    return None if getproxies().keys() & {"https", "all"} else _OutsideTransport(limits)
