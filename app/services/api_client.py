"""Shared HTTP client for Proxmox PVE and PBS API calls."""

from __future__ import annotations

import contextvars
import http.client
import io
import json
import logging
import ssl
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from urllib import error, parse

from app.config import API_TIMEOUT

logger = logging.getLogger(__name__)

# Tests talk to a local http server; the app never does.
ALLOW_PLAIN_HTTP = False

# Read calls made every minute in the background (the conductor's observer)
# would fill the log with a line per request: inside `quiet_reads()` the GET
# request lines and their errors are logged at DEBUG. The caller logs what
# matters (a server that stops or starts answering) itself, once.
_quiet = contextvars.ContextVar("api_client_quiet", default=False)


@contextmanager
def quiet_reads() -> Iterator[None]:
    token = _quiet.set(True)
    try:
        yield
    finally:
        _quiet.reset(token)


def quiet() -> bool:
    """Whether the current context asked for quiet reads."""
    return _quiet.get()


def _log_read(level: int, msg: str, *args: Any) -> None:
    logger.log(logging.DEBUG if _quiet.get() else level, msg, *args)


def _require_https(base_url: str, label: str) -> None:
    """Refuse to send an API token anywhere but over https (a cluster stored
    with an http:// URL before the form checked it)."""
    if not ALLOW_PLAIN_HTTP and parse.urlsplit(base_url).scheme.lower() != "https":
        raise APIError(f"{label} API URL {base_url} is not https:// — the API token is not sent over plain http")


def _https(host: str, port: int | None, timeout: float) -> http.client.HTTPSConnection:
    """HTTPS to a PVE/PBS: CA-verified, or pinned to the host's certificate
    (app.services.tls_trust) — never unchecked."""
    from app.services.tls_trust import PinnedHTTPSConnection

    return PinnedHTTPSConnection(host, port or 443, timeout=timeout)


# One open connection per server and thread (keep-alive): a sync asks the
# same PVE/PBS dozens of times, and each new connection costs a name lookup
# and a TLS handshake — occasionally seconds.
_local = threading.local()


def _pooled(scheme: str, host: str, port: int | None, timeout: float) -> http.client.HTTPConnection:
    pool: dict[tuple[str, str, int | None], http.client.HTTPConnection] = _local.__dict__.setdefault("pool", {})
    key = (scheme, host, port)
    conn = pool.get(key)
    if conn is None:
        if scheme == "https":
            conn = _https(host, port, timeout)
        else:
            conn = http.client.HTTPConnection(host, port, timeout=timeout)
        pool[key] = conn
    conn.timeout = timeout
    if conn.sock is not None:
        conn.sock.settimeout(timeout)
    return conn


def _send(url: str, headers: dict[str, str], timeout: float) -> bytes:
    """GET over the pooled connection; errors as urllib raises them (HTTPError
    for status >= 400, URLError otherwise), so callers handle both alike."""
    parts = parse.urlsplit(url)
    target = parts.path + (f"?{parts.query}" if parts.query else "")
    for first in (True, False):
        conn = _pooled(parts.scheme, parts.hostname or "", parts.port, timeout)
        reused = conn.sock is not None
        try:
            conn.request("GET", target, headers=headers)
            response = conn.getresponse()
            body = response.read()
        except (ConnectionResetError, BrokenPipeError, http.client.BadStatusLine) as exc:
            conn.close()
            if first and reused:
                continue  # the server closed the idle connection: open a new one at once
            raise error.URLError(exc) from exc
        except (OSError, http.client.HTTPException) as exc:
            conn.close()
            raise error.URLError(exc) from exc
        if response.will_close:
            conn.close()
        if response.status >= 400:
            raise error.HTTPError(url, response.status, response.reason, response.headers, io.BytesIO(body))
        return body
    raise AssertionError("unreachable")


def _send_body(method: str, url: str, headers: dict[str, str], body: bytes, timeout: float) -> bytes:
    """POST/PUT/DELETE with a form body over a fresh connection (write calls are
    rare, so no pooling). Raises urllib errors like `_send`."""
    parts = parse.urlsplit(url)
    target = parts.path + (f"?{parts.query}" if parts.query else "")
    if parts.scheme == "https":
        conn = _https(parts.hostname or "", parts.port, timeout)
    else:
        conn = http.client.HTTPConnection(parts.hostname or "", parts.port, timeout=timeout)
    try:
        conn.request(method, target, body=body, headers=headers)
        response = conn.getresponse()
        data = response.read()
        status, reason, resp_headers = response.status, response.reason, response.headers
    except (OSError, http.client.HTTPException) as exc:
        raise error.URLError(exc) from exc
    finally:
        conn.close()
    # Raise the HTTPError OUTSIDE the try: it subclasses URLError subclasses
    # OSError, so raising it above would be caught by the broad except and
    # downgraded to a bare URLError — discarding the response body, which is
    # where Proxmox puts the specifics (e.g. which parameter failed).
    if status >= 400:
        raise error.HTTPError(url, status, reason, resp_headers, io.BytesIO(data))
    return data


def api_send(
    method: str,
    base_url: str,
    path: str,
    auth_header: str,
    *,
    data: dict[str, Any] | None = None,
    timeout: float = API_TIMEOUT,
    label: str = "API",
) -> Any:
    """Authenticated POST/PUT/DELETE with a form-encoded body. Returns the parsed
    JSON 'data' field (e.g. a task UPID). No retries — write calls are not
    blindly repeatable."""
    _require_https(base_url, label)
    url = f"{base_url}{path}"
    headers = {
        "Authorization": auth_header,
        "Accept": "application/json",
        "Content-Type": "application/x-www-form-urlencoded",
    }
    body = parse.urlencode(data or {}).encode()
    short_path = path.replace("/api2/json", "")
    logger.info("→ %s %s %s …", label, method, short_path)
    try:
        raw = _send_body(method, url, headers, body, timeout)
    except error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        failure = APIError(f"{label} API returned HTTP {exc.code} for {method} {path}: {detail}")
        failure.status = exc.code  # a caller must tell a 403 from a 400
        raise failure from exc
    except error.URLError as exc:
        raise APIError(f"{label} API request failed for {method} {path}: {exc.reason}") from exc
    if not raw:
        return None
    payload = json.loads(raw)
    return payload.get("data") if isinstance(payload, dict) else None


def api_upload(
    base_url: str,
    path: str,
    auth_header: str,
    *,
    content: str,
    filename: str,
    data: bytes,
    timeout: float = 600.0,
    label: str = "API",
) -> Any:
    """multipart/form-data upload (e.g. a vztmpl to a PVE storage). Returns the
    parsed JSON 'data' field (the upload task's UPID)."""
    import secrets

    _require_https(base_url, label)
    boundary = "----bsentinel" + secrets.token_hex(16)
    pre = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="content"\r\n\r\n{content}\r\n'
        f'--{boundary}\r\nContent-Disposition: form-data; name="filename"; filename="{filename}"\r\n'
        "Content-Type: application/octet-stream\r\n\r\n"
    ).encode()
    body = pre + data + f"\r\n--{boundary}--\r\n".encode()
    headers = {
        "Authorization": auth_header,
        "Accept": "application/json",
        "Content-Type": f"multipart/form-data; boundary={boundary}",
    }
    short_path = path.replace("/api2/json", "")
    logger.info("→ %s POST %s (%d bytes)", label, short_path, len(data))
    try:
        raw = _send_body("POST", f"{base_url}{path}", headers, body, timeout)
    except error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise APIError(f"{label} API returned HTTP {exc.code} for POST {path}: {detail}") from exc
    except error.URLError as exc:
        raise APIError(f"{label} API request failed for POST {path}: {exc.reason}") from exc
    payload = json.loads(raw) if raw else {}
    return payload.get("data") if isinstance(payload, dict) else None


class APIError(RuntimeError):
    """Base error for Proxmox/PBS API calls."""

    status: int | None = None  # the HTTP code, where the caller needs to tell them apart


_MAX_RETRIES = 2  # 1 initial + 2 retries = 3 attempts total
_RETRY_BACKOFF = 1.5  # seconds; doubled on each retry


def _is_retryable_http(code: int) -> bool:
    """Server errors and rate-limits are worth retrying; 4xx client errors are not."""
    return code in (502, 503, 504, 429) or code >= 500


def api_get(
    base_url: str,
    path: str,
    auth_header: str,
    *,
    timeout: float = API_TIMEOUT,
    query: dict[str, str] | None = None,
    label: str = "API",
    retries: int = _MAX_RETRIES,
) -> Any:
    """Perform an authenticated GET and return the parsed JSON 'data' field."""
    return api_get_payload(base_url, path, auth_header, timeout=timeout, query=query, label=label, retries=retries).get(
        "data"
    )


def api_get_payload(
    base_url: str,
    path: str,
    auth_header: str,
    *,
    timeout: float = API_TIMEOUT,
    query: dict[str, str] | None = None,
    label: str = "API",
    retries: int = _MAX_RETRIES,
) -> dict[str, Any]:
    """Perform an authenticated GET and return the whole JSON body ('data' plus
    fields such as 'total'). Retries transient network errors and 5xx/429
    responses with exponential backoff; `retries=0` for calls whose failure
    is expected or has a fallback (no waiting for the same answer)."""
    _require_https(base_url, label)
    query_string = f"?{parse.urlencode(query)}" if query else ""
    url = f"{base_url}{path}{query_string}"
    headers = {"Authorization": auth_header, "Accept": "application/json"}

    short_path = path.replace("/api2/json", "")
    qs_short = f"?{parse.urlencode(query)}" if query else ""
    _log_read(logging.INFO, "→ %s %s%s …", label, short_path, qs_short)

    last_exc: Exception | None = None
    for attempt in range(retries + 1):
        t0 = time.monotonic()
        try:
            payload = json.loads(_send(url, headers, timeout))
            elapsed = time.monotonic() - t0
            if not isinstance(payload, dict):
                raise APIError(f"Unexpected {label} response for {path}")
            data = payload.get("data")
            _log_read(logging.INFO, "← %s %s%s → %s (%.1fs)", label, short_path, qs_short, type(data).__name__, elapsed)
            return payload
        except error.HTTPError as exc:
            elapsed = time.monotonic() - t0
            if attempt < retries and _is_retryable_http(exc.code):
                delay = _RETRY_BACKOFF * (2**attempt)
                _log_read(
                    logging.WARNING,
                    "← %s %s%s → HTTP %d (%.1fs), retry in %.1fs",
                    label,
                    short_path,
                    qs_short,
                    exc.code,
                    elapsed,
                    delay,
                )
                time.sleep(delay)
                last_exc = exc
                continue
            _log_read(logging.WARNING, "← %s %s%s → HTTP %d (%.1fs)", label, short_path, qs_short, exc.code, elapsed)
            detail = exc.read().decode("utf-8", errors="replace")
            failure = APIError(f"{label} API returned HTTP {exc.code} for {path}: {detail}")
            failure.status = exc.code
            raise failure from exc
        except error.URLError as exc:
            elapsed = time.monotonic() - t0
            # SSL / cert errors are never transient — fail fast.
            reason_str = str(exc.reason)
            is_ssl_error = isinstance(exc.reason, ssl.SSLError) or "SSL" in reason_str or "certificate" in reason_str
            if attempt < retries and not is_ssl_error:
                delay = _RETRY_BACKOFF * (2**attempt)
                _log_read(
                    logging.WARNING,
                    "← %s %s%s → ERROR (%.1fs): %s, retry in %.1fs",
                    label,
                    short_path,
                    qs_short,
                    elapsed,
                    exc.reason,
                    delay,
                )
                time.sleep(delay)
                last_exc = exc
                continue
            _log_read(
                logging.WARNING, "← %s %s%s → ERROR (%.1fs): %s", label, short_path, qs_short, elapsed, exc.reason
            )
            raise APIError(f"{label} API request failed for {path}: {exc.reason}") from exc

    # Should be unreachable, but satisfy type checker
    raise APIError(f"{label} API request failed for {path}") from last_exc


def api_get_bytes(
    base_url: str,
    path: str,
    auth_header: str,
    *,
    timeout: float = API_TIMEOUT,
    query: dict[str, str] | None = None,
    label: str = "API",
) -> bytes:
    """Authenticated GET of a file as it is (no JSON, no retries). The
    APIError of an HTTP error carries its code as `.status`."""
    _require_https(base_url, label)
    query_string = f"?{parse.urlencode(query)}" if query else ""
    headers = {"Authorization": auth_header, "Accept": "application/octet-stream"}
    try:
        return _send(f"{base_url}{path}{query_string}", headers, timeout)
    except error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        failure = APIError(f"{label} API returned HTTP {exc.code} for {path}: {detail}")
        failure.status = exc.code
        raise failure from exc
    except error.URLError as exc:
        raise APIError(f"{label} API request failed for {path}: {exc.reason}") from exc


def api_get_json(
    base_url: str,
    path: str,
    auth_header: str,
    *,
    timeout: float = API_TIMEOUT,
    query: dict[str, str] | None = None,
    label: str = "API",
    retries: int = _MAX_RETRIES,
) -> list[dict[str, Any]]:
    """Like api_get but asserts the result is a list."""
    data = api_get(base_url, path, auth_header, timeout=timeout, query=query, label=label, retries=retries)
    if not isinstance(data, list):
        raise APIError(f"Unexpected {label} response for {path}")
    return data


def api_get_dict(
    base_url: str,
    path: str,
    auth_header: str,
    *,
    timeout: float = API_TIMEOUT,
    query: dict[str, str] | None = None,
    label: str = "API",
    retries: int = _MAX_RETRIES,
) -> dict[str, Any]:
    """Like api_get but asserts the result is a dict."""
    data = api_get(base_url, path, auth_header, timeout=timeout, query=query, label=label, retries=retries)
    if not isinstance(data, dict):
        raise APIError(f"Unexpected {label} response for {path}")
    return data
