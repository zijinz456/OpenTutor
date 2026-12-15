"""URL validation utilities — SSRF prevention for user-supplied URLs."""

import asyncio
import ipaddress
import socket
from urllib.parse import urljoin, urlparse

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


async def fetch_public_text(url: str, *, timeout: float = 15.0) -> tuple[int, str]:
    """GET a public URL, checking and pinning every redirect hop.

    DNS is resolved again inside ``PublicHTTPTransport`` and the socket is
    connected to that address, so a name that flips to a private IP between
    the preflight and the connect is refused. Environment proxies are ignored.
    The body is read before the client closes.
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
            response = await client.get(current)
            if not response.is_redirect:
                return response.status_code, response.text
            location = response.headers.get("location")
            if not location:
                return response.status_code, response.text
            if hop == _MAX_REDIRECTS:
                break
            current = urljoin(current, location)
    raise ValidationError("Too many redirects")
