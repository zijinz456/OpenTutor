"""URL validation utilities — SSRF prevention for user-supplied URLs."""

import asyncio
import ipaddress
import socket
from urllib.parse import quote, urljoin, urlparse

import httpx

from config import settings
from libs.exceptions import ValidationError

_MAX_REDIRECTS = 5


def _is_blocked_ip(value: str) -> bool:
    ip = ipaddress.ip_address(value)
    return ip.is_private or ip.is_loopback or ip.is_reserved or ip.is_link_local


def validate_url(url: str) -> str:
    """Validate URL to prevent SSRF attacks."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValidationError("Only HTTP/HTTPS URLs are allowed")

    hostname = parsed.hostname
    if not hostname:
        raise ValidationError("Invalid URL")

    # Allow the deterministic local scrape fixture host before DNS resolution.
    if settings.scrape_fixture_dir and hostname.lower() == "opentutor-e2e.local":
        return url

    # Block internal/private IPs
    try:
        if _is_blocked_ip(hostname):
            raise ValidationError("Internal URLs are not allowed")
    except ValueError:
        # Not an IP — hostname, allow but check for obvious internal hostnames
        blocked_hosts = {
            "localhost",
            "127.0.0.1",
            "0.0.0.0",
            "[::]",
            "[::1]",
            "metadata.google.internal",
        }
        if hostname.lower() in blocked_hosts:
            raise ValidationError("Internal URLs are not allowed")
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            validate_hostname_dns(hostname)

    return url


def validate_hostname_dns(hostname: str) -> None:
    """Synchronously resolve hostnames for sync code paths and tests."""
    try:
        resolved = socket.getaddrinfo(hostname, None, proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        raise ValidationError("Hostname could not be resolved") from None

    for entry in resolved:
        resolved_ip = entry[4][0]
        if _is_blocked_ip(resolved_ip):
            raise ValidationError("Internal URLs are not allowed")


async def validate_url_dns(url: str) -> None:
    """Async DNS validation to avoid blocking the event loop."""
    parsed = urlparse(url)
    hostname = parsed.hostname
    if not hostname:
        return
    try:
        loop = asyncio.get_running_loop()
        resolved = await loop.getaddrinfo(hostname, None, proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        raise ValidationError("Hostname could not be resolved") from None
    for entry in resolved:
        resolved_ip = entry[4][0]
        if _is_blocked_ip(resolved_ip):
            raise ValidationError("Internal URLs are not allowed")


def _reject_url_text(url: str) -> None:
    if any(char in url for char in ("\r", "\n", "\x00")):
        raise ValidationError("Invalid URL")


_IpAddress = ipaddress.IPv4Address | ipaddress.IPv6Address


def _is_public_ip(address: _IpAddress) -> bool:
    if (
        address.is_multicast
        or address.is_reserved
        or address.is_link_local
        or address.is_unspecified
        or not address.is_global
    ):
        return False
    return True


def _ip_host(address: _IpAddress) -> str:
    if address.version == 6:
        return "[" + address.compressed + "]"
    return str(address)


async def _pinned_public_ips(hostname: str) -> list[_IpAddress]:
    """Resolve ``hostname`` and return only freshly checked public addresses.

    The address text comes from ``getaddrinfo``, not from the caller-supplied
    URL, so the request target can be built without copying that URL through.
    """
    try:
        resolved = await asyncio.get_running_loop().getaddrinfo(
            hostname,
            None,
            type=socket.SOCK_STREAM,
            proto=socket.IPPROTO_TCP,
        )
    except socket.gaierror as exc:
        raise httpx.ConnectError("Public destination DNS failed") from exc
    addresses: list[_IpAddress] = []
    for entry in resolved:
        try:
            addresses.append(ipaddress.ip_address(entry[4][0]))
        except ValueError as exc:
            raise httpx.ConnectError("Public destination DNS failed") from exc
    if not addresses or any(not _is_public_ip(item) for item in addresses):
        raise httpx.ConnectError("Non-public destination blocked")
    unique: list[_IpAddress] = []
    for item in addresses:
        if item not in unique:
            unique.append(item)
    return unique


def _encoded_suffix(parsed) -> str:
    path = quote(parsed.path or "/", safe="/%")
    if not path.startswith("/"):
        path = "/" + path
    if not parsed.query:
        return path
    return path + "?" + quote(parsed.query, safe="&=%+")


def _host_header(hostname: str, port: int | None, scheme: str) -> str:
    try:
        name = _ip_host(ipaddress.ip_address(hostname))
    except ValueError:
        try:
            name = hostname.encode("idna").decode("ascii")
        except UnicodeError as exc:
            raise ValidationError("Invalid URL") from exc
    default_port = 443 if scheme == "https" else 80
    if port and port != default_port:
        return name + ":" + str(port)
    return name


async def fetch_public_text(url: str, *, timeout: float = 15.0) -> tuple[int, str]:
    """GET a public URL, checking and pinning every redirect hop.

    Each request target is assembled from a checked scheme, an IP returned by
    a fresh DNS lookup, and an encoded path. The original hostname is sent
    only as the Host header (and TLS SNI). A name that flips to a private IP
    on that lookup is refused before the socket connects. Environment proxies
    are ignored. The body is read before the client closes.
    """
    from services.browser.public_http import PublicHTTPTransport

    _reject_url_text(url)
    async with httpx.AsyncClient(
        follow_redirects=False,
        timeout=timeout,
        transport=PublicHTTPTransport(),
        trust_env=False,
    ) as client:
        current = url
        for hop in range(_MAX_REDIRECTS + 1):
            _reject_url_text(current)
            validate_url(current)
            await validate_url_dns(current)
            parsed = urlparse(current)
            if parsed.username or parsed.password or not parsed.hostname:
                raise ValidationError("Invalid URL")
            addresses = await _pinned_public_ips(parsed.hostname)
            ip_host = _ip_host(addresses[0])
            if parsed.scheme == "https":
                scheme_prefix = "https://"
            elif parsed.scheme == "http":
                scheme_prefix = "http://"
            else:
                raise ValidationError("Only HTTP/HTTPS URLs are allowed")
            target = scheme_prefix + ip_host
            if parsed.port is not None:
                port_text = str(parsed.port)
                target = target + ":" + port_text
            suffix = _encoded_suffix(parsed)
            target = target + suffix
            response = await client.get(
                target,
                headers={
                    "Host": _host_header(
                        parsed.hostname, parsed.port, parsed.scheme
                    )
                },
                extensions={
                    "validated_public_ips": [str(item) for item in addresses],
                },
            )
            if not response.is_redirect:
                return response.status_code, response.text
            location = response.headers.get("location")
            if not location:
                return response.status_code, response.text
            if hop == _MAX_REDIRECTS:
                break
            current = urljoin(current, location)
    raise ValidationError("Too many redirects")
