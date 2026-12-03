"""Interceptors that ship with the router."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import time
from abc import ABC, abstractmethod
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from fastmcp.client.client import CallToolResult

from ._internal.model import (
    FieldValidator,
    FrozenModel,
    NonEmptyText,
    PositiveInt,
    PositiveSeconds,
)
from .contracts import Interceptor, InterceptorRequest, Operation, OperationContext
from .models import Tool


@dataclass(frozen=True, slots=True, kw_only=True)
class CacheSetRequest:
    """A cache key, value, and time to live in seconds."""

    key: str
    value: Any = field(repr=False)
    ttl: float

    def __post_init__(self) -> None:
        """Validate the fields; `ttl` must be a finite, positive number.

        Raises:
            pydantic.ValidationError: If a value is invalid.
        """
        _CACHE_SET_REQUEST(self)


@dataclass(frozen=True, slots=True, kw_only=True)
class InMemoryResultCacheStoreConfig:
    """Configuration of an in-memory result cache store."""

    max_entries: int = 1024

    def __post_init__(self) -> None:
        """Validate the fields; `max_entries` must be a positive integer.

        Raises:
            pydantic.ValidationError: If a value is invalid.
        """
        _STORE_CONFIG(self)


_CACHE_SET_REQUEST = FieldValidator(
    "CacheSetRequest", lambda: {"key": NonEmptyText, "ttl": PositiveSeconds}
)
_STORE_CONFIG = FieldValidator(
    "InMemoryResultCacheStoreConfig", lambda: {"max_entries": PositiveInt}
)


class ResultCacheStore(ABC):
    """Stores the cached results of `ToolResultCache`.

    `InMemoryResultCacheStore` is the default. Subclass it to share cached results
    between processes, for example in Redis; the store decides how to serialize
    the results. Keys start with the server ID followed by a colon.
    """

    @abstractmethod
    async def get(self, key: str) -> Any | None:
        """Return the unexpired result stored under `key`, or `None`."""

    @abstractmethod
    async def set(self, request: CacheSetRequest) -> None:
        """Store the requested value for its time to live."""

    @abstractmethod
    async def clear(self, prefix: str = "") -> None:
        """Remove every result whose key starts with `prefix`."""

    async def close(self) -> None:  # noqa: B027
        """Release the resources of the store; does nothing by default."""


class InMemoryResultCacheStore(ResultCacheStore):
    """Keeps cached results in memory, evicting the least recently used first."""

    def __init__(self, config: InMemoryResultCacheStoreConfig | None = None) -> None:
        """Create a store of at most `max_entries` results."""
        config = config if config is not None else InMemoryResultCacheStoreConfig()
        self._max_entries = config.max_entries
        self._entries: OrderedDict[str, tuple[float, Any]] = OrderedDict()

    def __len__(self) -> int:
        """Return the number of stored results, including expired ones."""
        return len(self._entries)

    async def get(self, key: str) -> Any | None:
        """Return the unexpired result stored under `key`, or `None`."""
        entry = self._entries.get(key)
        if entry is None:
            return None
        expires, value = entry
        if time.monotonic() >= expires:
            del self._entries[key]
            return None
        self._entries.move_to_end(key)
        return value

    async def set(self, request: CacheSetRequest) -> None:
        """Store `value` under `key` for `ttl` seconds."""
        key, value, ttl = request.key, request.value, request.ttl
        self._entries[key] = (time.monotonic() + ttl, value)
        self._entries.move_to_end(key)
        while len(self._entries) > self._max_entries:
            self._entries.popitem(last=False)

    async def clear(self, prefix: str = "") -> None:
        """Remove every result whose key starts with `prefix`."""
        if not prefix:
            self._entries.clear()
            return
        for key in [key for key in self._entries if key.startswith(prefix)]:
            del self._entries[key]


def _read_only(tool: Tool) -> bool:
    return tool.read_only


# Claims that change with every token issued to the same caller, not with what
# the caller may access.
_VOLATILE_CLAIMS = frozenset({"exp", "iat", "nbf", "jti"})


def caller_partition(context: OperationContext) -> str:  # noqa: ARG001
    """Return a fingerprint of the authorization context of the request being served.

    The default partition of `ToolResultCache`. Inside a request to an
    authenticated FastMCP server, such as the gateway, it is a SHA-256 digest of
    the caller's access token without its secret: the client ID, the client ID
    before FastMCP's `MultiAuth` qualified it, the subject, the scopes, the
    resource indicator, and every claim, such as a tenant or a role, except the
    claims that change with each issued token (`exp`, `iat`, `nbf`, and `jti`).
    Callers whose tokens differ in any of these never share a partition, and the
    token itself and its claim values never appear in it.

    Outside an authenticated request it is `"anonymous"`, so unauthenticated calls
    share one partition, which no authenticated caller's partition equals.
    """
    from fastmcp.server.dependencies import get_access_token

    token = get_access_token()
    if token is None:
        return "anonymous"
    claims = {
        name: value for name, value in (token.claims or {}).items() if name not in _VOLATILE_CLAIMS
    }
    authorization = {
        "client_id": token.client_id,
        "original_client_id": token.original_client_id,
        "subject": token.subject,
        "scopes": sorted(set(token.scopes)),
        "resource": token.resource,
        "claims": claims,
    }
    canonical = json.dumps(
        authorization, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=repr
    )
    return "token:" + hashlib.sha256(canonical.encode()).hexdigest()


class ToolResultCacheConfig(FrozenModel):
    """How `ToolResultCache` caches tool results.

    Raises:
        pydantic.ValidationError: If a value is invalid.
    """

    ttl: PositiveSeconds = 300.0
    """How long a result stays cached, in seconds."""

    store: ResultCacheStore | None = None
    """Where results are kept; an `InMemoryResultCacheStore` when `None`."""

    cacheable: Callable[[Tool], bool] | None = None
    """Selects the tools whose results are cached; the read-only tools when `None`."""

    partition: Callable[[OperationContext], str] | None = None
    """Returns the security context of a call, such as a tenant or user ID.

    Results are shared only between calls of the same partition, so one caller
    never receives a result fetched with another caller's permissions. When
    `None`, `caller_partition` separates the callers of an authenticated gateway.
    """


class ToolResultCache(Interceptor):
    """Caches the results of read-only tool calls.

    A call is cached when its tool is selected by `cacheable`, by default the
    tools whose server marks them `readOnlyHint`, and its arguments serialize to
    JSON. Identical calls, the same tool and the same arguments in the same
    partition, return the cached result until it expires; concurrent identical
    calls share one server call. The partition keeps the results of different
    security contexts apart; by default each authenticated gateway caller has its
    own.
    Errors and `None` results are not cached. Every caller receives its own copy
    of a cached `CallToolResult`, so changing one never changes the cache.

    Add it to the runtime's interceptors; it runs before the circuit breaker, so a
    cached result is returned even while the server is unavailable.

    Example:
        ```python
        cache = ToolResultCache(ToolResultCacheConfig(ttl=60))
        runtime = MCPRuntime(RuntimeConfig(interceptors=[cache]))
        ```
    """

    def __init__(self, config: ToolResultCacheConfig | None = None) -> None:
        """Create a cache; `ToolResultCacheConfig()` when `config` is `None`."""
        config = config if config is not None else ToolResultCacheConfig()
        self._config = config
        self._ttl = config.ttl
        self._store = config.store if config.store is not None else InMemoryResultCacheStore()
        self._cacheable = config.cacheable if config.cacheable is not None else _read_only
        self._partition = config.partition if config.partition is not None else caller_partition
        self._pending: dict[str, asyncio.Future[Any]] = {}

    @property
    def config(self) -> ToolResultCacheConfig:
        """The configuration of the cache."""
        return self._config

    @property
    def store(self) -> ResultCacheStore:
        """The store that keeps the cached results."""
        return self._store

    async def invalidate(self, server_id: str | None = None) -> None:
        """Drop the cached results of one server, or of every server."""
        await self._store.clear(f"{server_id}:" if server_id is not None else "")

    async def __call__(self, request: InterceptorRequest, /) -> Any:
        """Return the cached result of the call, or make the call and cache it."""
        context, call_next = request.context, request.call_next
        key = self._key(context)
        if key is None:
            return await call_next()
        cached = await self._store.get(key)
        if cached is not None:
            return _fresh(cached)
        pending = self._pending.get(key)
        if pending is not None:
            try:
                return _fresh(await asyncio.shield(pending))
            except asyncio.CancelledError:
                if not pending.cancelled():
                    raise
                # The call being shared was cancelled, not this one.
                return await call_next()
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending[key] = future
        try:
            result = await call_next()
        except Exception as error:
            future.set_exception(error)
            # The waiters re-raise it; the future must not report it as unretrieved.
            future.exception()
            raise
        except BaseException:
            future.cancel()
            raise
        else:
            future.set_result(result)
            if result is not None:
                await self._store.set(CacheSetRequest(key=key, value=_fresh(result), ttl=self._ttl))
            return result
        finally:
            del self._pending[key]

    def _key(self, context: OperationContext) -> str | None:
        tool = context.capability
        if (
            context.operation is not Operation.CALL_TOOL
            or not isinstance(tool, Tool)
            or not self._cacheable(tool)
        ):
            return None
        try:
            arguments = json.dumps(
                dict(context.arguments or {}), sort_keys=True, separators=(",", ":")
            )
        except (TypeError, ValueError):
            return None
        partition = self._partition(context)
        digest = hashlib.sha256(f"{partition}\0{arguments}".encode()).hexdigest()
        return f"{tool.server_id}:{tool.capability_id}:{digest}"


def _fresh(result: Any) -> Any:
    if isinstance(result, CallToolResult):
        return copy.deepcopy(result)
    return result
