"""HTTP transport shared by read-only rETH observations. Callers own the ledger and client."""

from collections.abc import Callable
from urllib.parse import urlsplit

import httpx

type HttpPost = Callable[[str, bytes], tuple[int, bytes]]


def validate_rpc_url(url: str) -> str:
    """Accept only a plain https URL without credentials, query, or fragment."""
    if not isinstance(url, str) or not url or any(ch.isspace() or ord(ch) < 32 for ch in url):
        raise ValueError("RPC URL must be a non-empty string without whitespace")
    parts = urlsplit(url)
    if parts.scheme != "https":
        raise ValueError("RPC URL must use https")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise ValueError("RPC URL must not contain userinfo")
    if parts.query or "?" in url:
        raise ValueError("RPC URL must not contain a query")
    if parts.fragment or "#" in url:
        raise ValueError("RPC URL must not contain a fragment")
    if not parts.hostname:
        raise ValueError("RPC URL must contain a host")
    _ = parts.port  # raises ValueError on an invalid port
    return url


def bounded_post(client: httpx.Client, max_bytes: int, malformed: type[ValueError]) -> HttpPost:
    """Keep the caller's response cap and exception type, including for non-200 replies."""

    def http_post(url: str, body: bytes) -> tuple[int, bytes]:
        with client.stream(
            "POST",
            url,
            content=body,
            headers={"Content-Type": "application/json"},
            follow_redirects=False,
        ) as reply:
            chunks: list[bytes] = []
            size = 0
            for chunk in reply.iter_bytes():
                size += len(chunk)
                if size > max_bytes:
                    raise malformed("response exceeds size cap")
                chunks.append(chunk)
            return reply.status_code, b"".join(chunks)

    return http_post
