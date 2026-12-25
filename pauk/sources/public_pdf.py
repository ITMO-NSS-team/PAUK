"""Download reviewed PDF evidence over a direct connection to a public address."""

from __future__ import annotations

import ipaddress
import socket
import ssl
from contextlib import closing
from http.client import HTTPConnection
from urllib.parse import urljoin, urlsplit, urlunsplit

from requests.utils import requote_uri

from pauk.urls import safe_evidence_url

_MAX_BYTES = 100 * 1024 * 1024
_MAX_REDIRECTS = 5


def _public_socket(host: str, port: int, timeout: float) -> socket.socket:
    addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    for _, _, _, _, sockaddr in addresses:
        ip = ipaddress.ip_address(sockaddr[0])
        if not ip.is_global or ip.is_multicast or (
            isinstance(ip, ipaddress.IPv6Address) and (
                ip.is_site_local or ip.ipv4_mapped or ip.sixtofour or ip.teredo
                or ip in ipaddress.ip_network("64:ff9b::/96")
            )
        ):
            raise ValueError("PDF host resolves to a non-public address")
    last_error = OSError("PDF host has no usable address")
    for family, kind, proto, _, sockaddr in addresses:
        sock = socket.socket(family, kind, proto)
        try:
            sock.settimeout(timeout)
            sock.connect(sockaddr)
            return sock
        except OSError as exc:
            last_error = exc
            sock.close()
    raise last_error


def download_public_pdf(url: str, timeout: float) -> bytes:
    """Fetch a bounded PDF, validating and pinning each hop before sending HTTP."""
    return download_public_pdf_with_url(url, timeout)[0]


def download_public_pdf_with_url(url: str, timeout: float) -> tuple[bytes, str]:
    """Return the PDF and the validated final URL used for its HTTP request."""
    for _ in range(_MAX_REDIRECTS + 1):
        checked = safe_evidence_url(url)
        if checked is None:
            raise ValueError("Invalid public PDF URL")
        parts = urlsplit(checked)
        host = parts.hostname
        if host is None:
            raise ValueError("Missing PDF host")
        tls = parts.scheme == "https"
        port = 443 if tls else 80
        with closing(_public_socket(host, port, timeout)) as sock, closing(HTTPConnection(host, port)) as conn:
            conn.auto_open = False
            conn.sock = ssl.create_default_context().wrap_socket(sock, server_hostname=host) if tls else sock
            target = requote_uri(urlunsplit(("", "", parts.path, parts.query, "")))
            conn.request("GET", target, headers={"Host": host, "Accept": "application/pdf"})
            with conn.getresponse() as response:
                if response.status in {301, 302, 303, 307, 308}:
                    location = response.getheader("Location")
                    if not location:
                        raise ValueError("Missing PDF redirect destination")
                    url = urljoin(checked, location)
                    continue
                if response.status != 200:
                    raise ValueError(f"PDF download failed with HTTP {response.status}")
                data = response.read(_MAX_BYTES + 1)
                if len(data) > _MAX_BYTES:
                    raise ValueError("PDF exceeds the download size limit")
                return data, checked
    raise ValueError("Too many PDF redirects")
