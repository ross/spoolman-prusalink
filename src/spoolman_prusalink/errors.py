"""Errors the Spoolman and PrusaLink clients raise, so callers never see `httpx` or parsing.

Each client sends through `send`, checks the answer with `check`, and parses inside
`parsing`. The bridge catches `ServiceError` and its subclasses only, so an error from
the bridge's own code isn't mistaken for a bad answer. `check_url` and `http_client` check
a URL when a client is built: one with no http or https scheme, no host, a port outside
0-65535, or a host that isn't valid IDNA is a `BadURL` there, and not a failure on every
request. A URL that passes may still be unreachable.
"""

from __future__ import annotations

from collections.abc import Hashable, Iterator, MutableMapping
from contextlib import contextmanager
from typing import Any

import httpx

# How much of an error answer's body to keep for the log.
_BODY = 200


class ServiceError(Exception):
    """A request to Spoolman or the printer failed. `str()` says how, for the log.

    `summary` is the same without the body of an error answer. Tell a new failure from
    a repeat by it: a proxy's error page can change on every request, such as with a
    request ID, and that mustn't log the failure again.
    """

    def __init__(self, message: str, summary: str | None = None) -> None:
        super().__init__(message)
        self.summary = message if summary is None else summary


def record_failure(failing: MutableMapping, key: Hashable, error: ServiceError) -> bool:
    """Note `error` as what's failing at `key`. Returns whether it's new or changed."""
    text = error.summary
    new = failing.get(key) != text
    failing[key] = text
    return new


class Unreachable(ServiceError):
    """No answer: the connection was refused or dropped, or the request timed out."""


class BadURL(ServiceError):
    """The URL a client is given can't be used, and asking again won't change that.

    httpx refuses it, its scheme isn't http or https, it has no host, its port is outside
    0-65535, or its host isn't valid IDNA. `str()`
    is the reason only, so a caller can name the setting. `url` is the URL.
    """

    def __init__(self, url: str, reason: str) -> None:
        super().__init__(reason)
        self.url = url


def check_url(url: str) -> None:
    """Raise `BadURL` unless `url` is one a client can send to, as far as the URL goes."""
    try:
        parsed = httpx.URL(url)
        parsed.host  # noqa: B018 - Decoding the host raises for one that isn't valid IDNA.
        port = parsed.port
    except httpx.InvalidURL as e:
        raise BadURL(url, str(e)) from e
    except UnicodeError as e:  # `idna` raises its own subclass of this.
        raise BadURL(url, f"the host isn't valid: {e}") from e
    if parsed.scheme not in ("http", "https"):
        raise BadURL(url, "it must start with http:// or https://")
    if not parsed.host:
        raise BadURL(url, "it has no host")
    if port is not None and not 0 <= port <= 65535:
        raise BadURL(url, f"port {port} is outside 0-65535")


def http_client(url: str, **kwargs: Any) -> httpx.AsyncClient:
    """Build an `httpx.AsyncClient` with `url` as its base URL. Raises `BadURL`."""
    check_url(url)  # The client parses `url` as `check_url` does.
    return httpx.AsyncClient(base_url=url, **kwargs)


class BadAnswer(ServiceError):
    """An answer that can't be used: an error status, or a body that can't be read.

    `status` is the HTTP status, or None when the body was the problem. An error that
    may pass, such as a server error, a timeout (408) or a rate limit (429), is a
    `BadAnswer` and not one of its subclasses.
    """

    def __init__(self, message: str, status: int | None = None, summary: str | None = None) -> None:
        super().__init__(message, summary)
        self.status = status


class Rejected(BadAnswer):
    """The service refused the request, and asking again won't change that.

    That's a client error status other than 408 and 429, or a refusal the client
    recognizes in a successful answer.
    """


class NotFound(Rejected):
    """404: what the request names doesn't exist, such as a deleted spool."""


class Busy(Rejected):
    """The service can't do it in its current state: a 409, such as from a printer that's
    printing, or a device that says it's busy, such as the tag station's reader during a poll.
    """


async def send(client: httpx.AsyncClient, method: str, url: str, **kwargs: Any) -> httpx.Response:
    """Send a request. Raises `Unreachable`, or `BadAnswer` for an answer httpx can't read."""
    try:
        return await client.request(method, url, **kwargs)
    except httpx.TransportError as e:
        raise Unreachable(str(e) or type(e).__name__) from e
    except httpx.HTTPError as e:  # Such as a body that can't be decoded.
        raise BadAnswer(str(e) or type(e).__name__) from e


def check(resp: httpx.Response) -> None:
    """Raise the error that fits an answer's status, unless it's a success (2xx)."""
    if resp.is_success:
        return
    code = resp.status_code
    summary = f"{code} {resp.reason_phrase} for {resp.request.method} {resp.request.url.path}"
    body = resp.text.strip()[:_BODY]
    message = f"{summary}: {body}" if body else summary
    if code == 404:
        raise NotFound(message, code, summary)
    if code == 409:
        raise Busy(message, code, summary)
    if resp.is_client_error and code not in (408, 429):
        raise Rejected(message, code, summary)
    raise BadAnswer(message, code, summary)


@contextmanager
def parsing(what: str) -> Iterator[None]:
    """Turn an error parsing `what` into a `BadAnswer`. Keep only parsing inside it."""
    try:
        yield
    except (ValueError, KeyError, TypeError, AttributeError) as e:
        raise BadAnswer(f"can't read {what}: {type(e).__name__}: {e}") from e
