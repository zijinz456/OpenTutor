"""HTTPX transport that connects only to freshly validated public IPs.

Keep URL/cookie semantics at the client layer. Pin the socket destination here,
while preserving the original HTTP Host and TLS server name. Separate origin
pools prevent two hostnames on the same IP from sharing a TLS connection.
"""

import asyncio
import ipaddress
import socket

import httpx


def _host_header_hostname(header: str) -> str:
    if header.startswith("["):
        end = header.find("]")
        if end > 1:
            return header[1:end]
        return ""
    return header.split(":", 1)[0]


def _fetch_target(request: httpx.Request) -> httpx.URL:
    """Apply a pinned fetch's path, query, and port without changing its host."""
    path = request.extensions.get("public_fetch_path")
    query = request.extensions.get("public_fetch_query")
    port = request.extensions.get("public_fetch_port")
    if path is None and query is None and port is None:
        return request.url
    if (
        not isinstance(path, str)
        or not path.startswith("/")
        or any(char in path for char in ("\r", "\n", "\x00", "\\"))
    ):
        raise httpx.ConnectError("Non-public destination blocked", request=request)
    if query is not None and (
        not isinstance(query, str)
        or any(char in query for char in ("\r", "\n", "\x00"))
    ):
        raise httpx.ConnectError("Non-public destination blocked", request=request)
    if port is not None and (not isinstance(port, int) or not 1 <= port <= 65535):
        raise httpx.ConnectError("Non-public destination blocked", request=request)
    raw_path = path.encode("utf-8")
    if query:
        raw_path += b"?" + query.encode("utf-8")
    if port is None:
        return request.url.copy_with(raw_path=raw_path)
    return request.url.copy_with(raw_path=raw_path, port=port)


def _sni_hostname(request: httpx.Request) -> str:
    """Keep TLS aimed at the original name when the URL host is a pinned IP."""
    raw = request.url.raw_host.decode("ascii")
    try:
        ipaddress.ip_address(raw)
    except ValueError:
        return raw
    return _host_header_hostname(request.headers.get("host", "")) or raw


class PublicHTTPTransport(httpx.AsyncBaseTransport):
    """Prevent DNS rebinding between URL preflight and the actual connection.

    ``allow_private`` is only for pinned local endpoints such as loopback
    Ollama. It still rejects link-local, reserved, and mixed public/private
    answers. The default keeps every non-global address blocked.
    """

    def __init__(self, *, allow_private: bool = False) -> None:
        self._allow_private = allow_private
        self._transports: dict[
            tuple[str, str, int | None], httpx.AsyncHTTPTransport
        ] = {}

    async def _resolve(self, request: httpx.Request) -> list[str]:
        host = request.url.raw_host.decode("ascii")
        try:
            addresses = [ipaddress.ip_address(host)]
        except ValueError:
            timeout = request.extensions.get("timeout", {}).get("connect", 15)
            try:
                async with asyncio.timeout(timeout):
                    records = await asyncio.get_running_loop().getaddrinfo(
                        host,
                        request.url.port
                        or (443 if request.url.scheme == "https" else 80),
                        type=socket.SOCK_STREAM,
                        proto=socket.IPPROTO_TCP,
                    )
            except TimeoutError as exc:
                raise httpx.ConnectTimeout(
                    "Public destination DNS timed out", request=request
                ) from exc
            except socket.gaierror as exc:
                raise httpx.ConnectError(
                    "Public destination DNS failed", request=request
                ) from exc
            addresses = [ipaddress.ip_address(record[4][0]) for record in records]
        if not addresses or any(
            not self._address_allowed(address) for address in addresses
        ):
            raise httpx.ConnectError("Non-public destination blocked", request=request)
        if any(address.is_global for address in addresses) and any(
            not address.is_global for address in addresses
        ):
            raise httpx.ConnectError("Non-public destination blocked", request=request)
        return list(dict.fromkeys(str(address) for address in addresses))

    def _pinned_addresses(self, request: httpx.Request) -> list[str]:
        addresses: list[str] = []
        for item in request.extensions.get("validated_public_ips") or ():
            try:
                address = ipaddress.ip_address(str(item))
            except ValueError as exc:
                raise httpx.ConnectError(
                    "Non-public destination blocked", request=request
                ) from exc
            if not self._address_allowed(address):
                raise httpx.ConnectError(
                    "Non-public destination blocked", request=request
                )
            addresses.append(str(address))
        if not addresses:
            raise httpx.ConnectError(
                "Non-public destination blocked", request=request
            )
        return list(dict.fromkeys(addresses))

    def _address_allowed(
        self, address: ipaddress.IPv4Address | ipaddress.IPv6Address
    ) -> bool:
        if (
            address.is_multicast
            or address.is_reserved
            or address.is_link_local
            or address.is_unspecified
        ):
            return False
        if address.is_global:
            return True
        return self._allow_private and (address.is_loopback or address.is_private)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.url.scheme not in {"http", "https"} or not request.url.host:
            raise httpx.ConnectError(
                "Only public HTTP(S) destinations are allowed", request=request
            )
        target = _fetch_target(request)
        if request.extensions.get("validated_public_ips"):
            addresses = self._pinned_addresses(request)
        else:
            addresses = await self._resolve(request)
        origin = (target.scheme, target.host, target.port)
        if origin not in self._transports:
            self._transports[origin] = httpx.AsyncHTTPTransport()
        for index, address in enumerate(addresses):
            extensions = dict(request.extensions)
            extensions["sni_hostname"] = _sni_hostname(request)
            pinned = httpx.Request(
                request.method,
                target.copy_with(host=address),
                headers=request.headers,
                stream=request.stream,
                extensions=extensions,
            )
            try:
                return await self._transports[origin].handle_async_request(pinned)
            except (httpx.ConnectError, httpx.ConnectTimeout):
                if index == len(addresses) - 1:
                    raise
        raise AssertionError("A validated destination must have at least one address")

    async def aclose(self) -> None:
        for transport in self._transports.values():
            await transport.aclose()
        self._transports.clear()
