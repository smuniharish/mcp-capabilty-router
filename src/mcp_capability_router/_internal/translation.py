"""Translation of FastMCP, MCP, and transport errors into router errors.

FastMCP and the MCP SDK take a noticeable time to import, and errors only need
translating once a client exists, so they are imported on first use.
"""

from __future__ import annotations

import functools
import re
from typing import TYPE_CHECKING

from ..errors import (
    AuthenticationError,
    AuthorizationError,
    InvalidRequestError,
    MCPCapabilityRouterError,
    PromptRetrievalError,
    ProtocolError,
    RateLimitError,
    ResourceReadError,
    ServerConnectionError,
    ServerError,
    ServerUnavailableError,
    ToolExecutionError,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Iterator

    from mcp.shared.exceptions import MCPError


@functools.cache
def _codes() -> tuple[frozenset[int], frozenset[int], int, int]:
    from mcp import types

    invalid = frozenset(
        {
            types.INVALID_PARAMS,
            types.INVALID_REQUEST,
            types.METHOD_NOT_FOUND,
            types.URL_ELICITATION_REQUIRED,
        }
    )
    protocol = frozenset(
        {
            types.PARSE_ERROR,
            types.HEADER_MISMATCH,
            types.UNSUPPORTED_PROTOCOL_VERSION,
            types.MISSING_REQUIRED_CLIENT_CAPABILITY,
        }
    )
    return invalid, protocol, types.CONNECTION_CLOSED, types.REQUEST_TIMEOUT


_URL = re.compile(
    r"(?P<scheme>[a-zA-Z][\w+.-]*://)(?:[^\s'\"@?#]*@)?(?P<rest>[^\s'\"?#]*)"
    r"(?:\?[^\s'\"#]*)?(?:#[^\s'\"]*)?"
)


def redact_urls(message: str) -> str:
    """Remove the user information, query strings, and fragments of the URLs in `message`.

    Transport errors name the URL they failed on, and server URLs often carry
    credentials as `user:password@`, as query parameters such as `api_key`, or
    as fragments such as `#access_token=`. User information is matched up to the
    last `@` before any query, so an unencoded `/` in a password stays hidden.
    """
    return _URL.sub(r"\g<scheme>\g<rest>", message)


def _transport(error: BaseException) -> str:
    return redact_urls(str(error)) or type(error).__name__


def _causes(error: BaseException) -> Iterator[BaseException]:
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


def _from_mcp_error(error: MCPError) -> Exception:
    invalid, protocol, connection_closed, request_timeout = _codes()
    code = error.error.code
    message = error.error.message
    if code in invalid:
        return InvalidRequestError(message)
    if code in protocol:
        return ProtocolError(message)
    if code == connection_closed:
        return ServerConnectionError(message)
    if code == request_timeout:
        return TimeoutError(message)
    return ServerError(message)


def _from_status(status: int, message: str) -> Exception:
    if status == 401:
        return AuthenticationError(message)
    if status == 403:
        return AuthorizationError(message)
    if status == 408:
        return TimeoutError(message)
    if status == 429:
        return RateLimitError(message)
    if status >= 500:
        return ServerUnavailableError(message)
    if status in {404, 405, 406, 415}:
        return ProtocolError(message)
    return InvalidRequestError(message)


def _translate_one(error: BaseException) -> Exception | None:
    import anyio
    import httpx2
    from fastmcp import exceptions as fastmcp_errors
    from mcp.client.subscriptions import SubscriptionLost
    from mcp.shared.exceptions import MCPError

    match error:
        case MCPCapabilityRouterError():
            return error
        case fastmcp_errors.ToolError():
            return ToolExecutionError(str(error))
        case fastmcp_errors.ResourceError():
            return ResourceReadError(str(error))
        case fastmcp_errors.PromptError():
            return PromptRetrievalError(str(error))
        case fastmcp_errors.AuthorizationError():
            return AuthorizationError(str(error))
        case (
            fastmcp_errors.NotFoundError()
            | fastmcp_errors.ValidationError()
            | fastmcp_errors.DisabledError()
        ):
            return InvalidRequestError(str(error))
        case MCPError():
            return _from_mcp_error(error)
        case httpx2.HTTPStatusError():
            return _from_status(error.response.status_code, _transport(error))
        case httpx2.TimeoutException() | TimeoutError():
            return TimeoutError(_transport(error))
        case (
            SubscriptionLost()
            | httpx2.TransportError()
            | anyio.BrokenResourceError()
            | anyio.ClosedResourceError()
            | anyio.EndOfStream()
            | OSError()
        ):
            return ServerConnectionError(_transport(error))
        case _:
            return None


def translate_error(error: Exception) -> Exception:
    """Return the router error that best describes a FastMCP or transport error.

    The cause chain of `error` is searched for the first recognized exception;
    unrecognized errors are returned unchanged. A new error is chained to
    `error`, unless a message in the chain names a URL with credentials, which
    the new error's message leaves out; the chain is then dropped, so that
    tracebacks and logs do not repeat them.
    """
    chain = list(_causes(error))
    for cause in chain:
        replacement = _translate_one(cause)
        if replacement is None:
            continue
        if all(replacement is not item for item in chain):
            disclosing = any(redact_urls(str(item)) != str(item) for item in chain)
            replacement.__cause__ = None if disclosing else error
            replacement.__suppress_context__ = True
        return replacement
    return error


async def translated[T](awaitable: Awaitable[T]) -> T:
    """Await `awaitable`, translating the errors it raises."""
    try:
        return await awaitable
    except Exception as error:
        replacement = translate_error(error)
        if replacement is error:
            raise
        raise replacement  # noqa: B904 - `translate_error` chains it
