"""Explicit proxy routing for isolated browser contexts and standalone requests."""
from __future__ import annotations

import base64
import os
import re
from urllib.parse import urlsplit

import requests

from .config import LauncherConfig


def proxy_url(value: str, *, browser: bool) -> str:
    if value == "configured":
        value = os.environ.get("DRISSIONPAGE_PROXY", "")
        if not value:
            raise ValueError("Set DRISSIONPAGE_PROXY or supply an explicit proxy address.")
    # Chrome also accepts proxy chains and DIRECT rules. Allow only a single
    # endpoint, and never include the raw value (possibly credentials) in errors.
    invalid = "Expected one HTTP, HTTPS or SOCKS5 proxy, e.g. http://127.0.0.1:7890."
    if not value or re.search(r"[\s\x00-\x1f\x7f\\?#]", value):
        raise ValueError(invalid)
    try:
        parsed = urlsplit(value if "://" in value else "http://" + value)
        port = parsed.port
        host = parsed.hostname
    except ValueError:
        raise ValueError(invalid) from None
    if (parsed.scheme not in ("http", "https", "socks5", "socks5h") or not port or not host
            or parsed.path not in ("", "/")):
        raise ValueError(invalid)
    auth, sep, endpoint = parsed.netloc.rpartition("@")
    if not re.fullmatch(r"(?:[a-zA-Z0-9._-]+|\[[a-fA-F0-9:.]+\]):[0-9]+", endpoint):
        raise ValueError(invalid)
    if sep and browser:
        raise ValueError("Chrome proxy URLs cannot include credentials. Use http_request or a local forwarding proxy.")
    if sep and (not parsed.username or "@" in auth):
        raise ValueError(invalid)
    scheme = parsed.scheme
    if scheme.startswith("socks5"):
        # Match Chrome's remote DNS behavior for standalone requests too.
        scheme = "socks5" if browser else "socks5h"
    return f"{scheme}://{auth}{sep}{endpoint.lower()}"


def http_request(args: dict, config: LauncherConfig) -> dict:
    """GET/HEAD in a fresh session without cookies, environment or .netrc."""
    url = args["url"]
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username is not None:
        raise ValueError("Use an HTTP(S) URL without embedded credentials.")
    method = args.get("method", "GET")
    if method not in ("GET", "HEAD"):
        raise ValueError("Only GET and HEAD are supported.")
    proxy = proxy_url(args["proxy"], browser=False) if "proxy" in args else None
    timeout = (args.get("timeout") or config.timeout * 1000) / 1000
    limit = min(args.get("maxBytes", config.max_payload), config.max_payload)
    if timeout <= 0 or limit <= 0:
        raise ValueError("timeout and maxBytes must be positive (timeout=0 uses the default).")
    with requests.Session() as session:
        session.trust_env = False
        if proxy:
            session.proxies = {"http": proxy, "https": proxy}
        try:
            with session.request(method, url, timeout=timeout, stream=True,
                                 allow_redirects=args.get("followRedirects", True)) as response:
                data = bytearray()
                for chunk in response.iter_content(min(65536, limit + 1)):
                    data.extend(chunk[:limit + 1 - len(data)])
                    if len(data) > limit:
                        break
                content_type = response.headers.get("Content-Type", "")
                mime = content_type.partition(";")[0].strip().lower()
                binary = not (mime.startswith("text/") or mime.endswith(("json", "xml", "javascript")))
                raw = data[:limit]
                if binary:
                    body = base64.b64encode(raw).decode("ascii")
                else:
                    encoding = response.encoding if "charset=" in content_type.lower() else "utf-8"
                    try:
                        body = raw.decode(encoding or "utf-8", errors="replace")
                    except LookupError:
                        body = raw.decode("utf-8", errors="replace")
                return {"url": response.url, "status": response.status_code, "proxied": bool(proxy),
                        "contentType": content_type, "body": body, "base64Encoded": binary,
                        "bodyTruncated": len(data) > limit}
        except requests.RequestException as exc:
            # Transport exceptions can contain the complete proxy URL.
            raise RuntimeError(f"HTTP request failed ({type(exc).__name__}). Check the URL, proxy and timeout.") from None
