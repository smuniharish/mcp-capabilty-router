from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from fastmcp.client.client import CallToolResult
from mcp import types
from pydantic import ValidationError

import mcp_capability_router.interceptors as interceptors
from mcp_capability_router import (
    CacheSetRequest,
    ExecuteRequest,
    InMemoryResultCacheStore,
    InMemoryResultCacheStoreConfig,
    InterceptorRequest,
    MCPRuntime,
    Operation,
    OperationContext,
    RefreshPolicy,
    RegisterServerRequest,
    RuntimeConfig,
    ServerConnectionError,
    ToolResultCache,
    ToolResultCacheConfig,
)
from tests.support import FakeAdapter, mcp_tool, resource, tool

READ_ONLY = tool("crm", "search", metadata={"annotations": {"read_only_hint": True}})
WRITER = tool("crm", "delete")


def call(capability: Any = READ_ONLY, **arguments: Any) -> OperationContext:
    return OperationContext(
        server_id="crm",
        operation=Operation.CALL_TOOL,
        capability=capability,
        arguments=arguments,
    )


class Counter:
    """A `call_next` that counts its calls and returns their number."""

    def __init__(self, result: Any = "result") -> None:
        self.calls = 0
        self.result = result

    async def __call__(self) -> Any:
        self.calls += 1
        await asyncio.sleep(0)
        return self.result


class TestInMemoryResultCacheStore:
    @pytest.mark.parametrize("value", [0, -1, True, 1.5, "2"])
    def test_rejects_invalid_sizes(self, value: Any) -> None:
        with pytest.raises(ValidationError):
            InMemoryResultCacheStore(InMemoryResultCacheStoreConfig(max_entries=value))

    async def test_evicts_least_recently_used_and_expired_entries(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        now = 0.0

        def monotonic() -> float:
            return now

        monkeypatch.setattr(interceptors, "time", SimpleNamespace(monotonic=monotonic))
        store = InMemoryResultCacheStore(InMemoryResultCacheStoreConfig(max_entries=2))
        await store.set(CacheSetRequest(key="a", value=1, ttl=60))
        await store.set(CacheSetRequest(key="b", value=2, ttl=60))
        assert await store.get("a") == 1
        await store.set(CacheSetRequest(key="c", value=3, ttl=60))
        assert len(store) == 2
        assert await store.get("b") is None
        assert await store.get("a") == 1
        await store.set(CacheSetRequest(key="d", value=4, ttl=0.001))
        assert await store.get("d") == 4
        now += 0.002
        assert await store.get("d") is None
        assert len(store) == 1

    async def test_clears_by_prefix(self) -> None:
        store = InMemoryResultCacheStore()
        for key in ("crm:1", "crm:2", "billing:1"):
            await store.set(CacheSetRequest(key=key, value=key, ttl=60))
        await store.clear("crm:")
        assert [await store.get(key) for key in ("crm:1", "billing:1")] == [None, "billing:1"]
        await store.clear()
        assert len(store) == 0
        await store.close()


class TestToolResultCache:
    @pytest.mark.parametrize(
        ("options", "message"),
        [
            ({"ttl": 0}, "ttl"),
            ({"ttl": True}, "ttl"),
            ({"ttl": float("nan")}, "ttl"),
            ({"ttl": float("inf")}, "ttl"),
            ({"store": object()}, "store"),
            ({"cacheable": 42}, "cacheable"),
            ({"partition": 42}, "partition"),
            ({"unknown": 1}, "unknown"),
        ],
    )
    def test_rejects_invalid_options(self, options: dict[str, Any], message: str) -> None:
        with pytest.raises(ValidationError, match=message):
            ToolResultCacheConfig(**options)

    def test_exposes_its_configuration(self) -> None:
        store = InMemoryResultCacheStore(InMemoryResultCacheStoreConfig(max_entries=4))
        config = ToolResultCacheConfig(ttl=30, store=store)
        cache = ToolResultCache(config)
        assert (cache.config, cache.store) == (config, store)
        assert ToolResultCache().config == ToolResultCacheConfig()

    async def test_caches_read_only_calls_by_arguments(self) -> None:
        cache = ToolResultCache()
        counter = Counter()
        assert await cache(InterceptorRequest(context=call(q="a"), call_next=counter)) == "result"
        assert await cache(InterceptorRequest(context=call(q="a"), call_next=counter)) == "result"
        assert counter.calls == 1
        await cache(InterceptorRequest(context=call(q="b"), call_next=counter))
        assert counter.calls == 2
        assert isinstance(cache.store, InMemoryResultCacheStore)
        assert len(cache.store) == 2

    async def test_keeps_partitions_apart(self) -> None:
        cache = ToolResultCache(
            ToolResultCacheConfig(partition=lambda context: context.arguments["tenant"])
        )
        alice, bob = Counter("alice"), Counter("bob")
        results = await asyncio.gather(
            cache(InterceptorRequest(context=call(q="a", tenant="alice"), call_next=alice)),
            cache(InterceptorRequest(context=call(q="a", tenant="bob"), call_next=bob)),
            cache(InterceptorRequest(context=call(q="a", tenant="alice"), call_next=alice)),
        )
        assert results == ["alice", "bob", "alice"]
        assert (alice.calls, bob.calls) == (1, 1)
        await cache.invalidate("crm")
        assert (
            await cache(InterceptorRequest(context=call(q="a", tenant="bob"), call_next=bob))
            == "bob"
        )
        assert bob.calls == 2

    async def test_partitions_by_the_access_token_of_the_caller(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import fastmcp.server.dependencies as dependencies
        from fastmcp.server.auth import AccessToken

        token: AccessToken | None = None
        monkeypatch.setattr(dependencies, "get_access_token", lambda: token)
        assert interceptors.caller_partition(call()) == "anonymous"
        token = AccessToken(token="secret", client_id="app", scopes=[])
        authenticated = interceptors.caller_partition(call())
        assert authenticated.startswith("token:")
        assert authenticated != "anonymous"
        cache = ToolResultCache()
        counter = Counter()
        await cache(InterceptorRequest(context=call(q="a"), call_next=counter))
        token = None
        await cache(InterceptorRequest(context=call(q="a"), call_next=counter))
        await cache(InterceptorRequest(context=call(q="a"), call_next=counter))
        assert counter.calls == 2

    def test_partition_fingerprints_the_whole_authorization_context(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import fastmcp.server.dependencies as dependencies
        from fastmcp.server.auth import AccessToken

        base: dict[str, Any] = {
            "token": "bearer-secret",
            "client_id": "app",
            "scopes": ["b", "a"],
            "subject": "alice",
            "claims": {"tenant": "acme", "role": "reader", "exp": 1, "iat": 1, "jti": "x"},
        }
        current: list[AccessToken] = []
        monkeypatch.setattr(dependencies, "get_access_token", lambda: current[-1])

        def partition(**changes: Any) -> str:
            current.append(AccessToken(**(base | changes)))
            return interceptors.caller_partition(call())

        same = partition()
        assert same == partition(
            token="another-secret",
            scopes=["a", "b", "a"],
            expires_at=99,
            claims={"role": "reader", "tenant": "acme", "exp": 2, "iat": 2, "nbf": 2, "jti": "y"},
        )
        different = [
            partition(claims={"tenant": "globex", "role": "reader"}),
            partition(claims={"tenant": "acme", "role": "admin"}),
            partition(claims={"tenant": "acme", "role": "reader", "department": "hr"}),
            partition(subject="bob"),
            partition(subject=None),
            partition(client_id="other"),
            partition(original_client_id="source:app"),
            partition(scopes=["a"]),
            partition(resource="https://api.example.com"),
        ]
        assert len({same, *different}) == len(different) + 1
        assert "anonymous" not in different
        for value in (same, *different):
            assert "secret" not in value
            assert "acme" not in value
            assert "alice" not in value

    async def test_skips_uncacheable_operations(self) -> None:
        cache = ToolResultCache()
        counter = Counter()
        read = OperationContext(
            server_id="crm",
            operation=Operation.READ_RESOURCE,
            capability=resource("crm", "file:///a", "a"),
        )
        for context in (call(WRITER), call(q=object()), read, read):
            await cache(InterceptorRequest(context=context, call_next=counter))
        assert counter.calls == 4
        custom = ToolResultCache(
            ToolResultCacheConfig(cacheable=lambda capability: capability.name == "delete")
        )
        await custom(InterceptorRequest(context=call(WRITER), call_next=counter))
        await custom(InterceptorRequest(context=call(WRITER), call_next=counter))
        assert counter.calls == 5

    async def test_none_results_and_errors_are_not_cached(self) -> None:
        cache = ToolResultCache()
        empty = Counter(result=None)
        await cache(InterceptorRequest(context=call(), call_next=empty))
        await cache(InterceptorRequest(context=call(), call_next=empty))
        assert empty.calls == 2

        async def failing() -> Any:
            raise ServerConnectionError("down")

        with pytest.raises(ServerConnectionError):
            await cache(InterceptorRequest(context=call(), call_next=failing))
        counter = Counter()
        assert await cache(InterceptorRequest(context=call(), call_next=counter)) == "result"

    async def test_concurrent_identical_calls_share_one_call(self) -> None:
        cache = ToolResultCache()
        release = asyncio.Event()
        calls = 0

        async def slow() -> str:
            nonlocal calls
            calls += 1
            await release.wait()
            return "shared"

        tasks = [
            asyncio.create_task(cache(InterceptorRequest(context=call(), call_next=slow)))
            for _ in range(3)
        ]
        await asyncio.sleep(0.01)
        release.set()
        assert await asyncio.gather(*tasks) == ["shared"] * 3
        assert calls == 1

    async def test_waiters_share_the_error_of_the_call(self) -> None:
        cache = ToolResultCache()
        release = asyncio.Event()

        async def failing() -> Any:
            await release.wait()
            raise ServerConnectionError("down")

        tasks = [
            asyncio.create_task(cache(InterceptorRequest(context=call(), call_next=failing)))
            for _ in range(2)
        ]
        await asyncio.sleep(0.01)
        release.set()
        results = await asyncio.gather(*tasks, return_exceptions=True)
        assert all(isinstance(result, ServerConnectionError) for result in results)

    async def test_waiters_call_themselves_when_the_shared_call_is_cancelled(self) -> None:
        cache = ToolResultCache()
        started = asyncio.Event()

        async def stuck() -> str:
            started.set()
            await asyncio.Event().wait()
            return "never"

        leader = asyncio.create_task(cache(InterceptorRequest(context=call(), call_next=stuck)))
        await started.wait()
        waiter = asyncio.create_task(
            cache(InterceptorRequest(context=call(), call_next=Counter("own")))
        )
        await asyncio.sleep(0)
        leader.cancel()
        assert await waiter == "own"
        with pytest.raises(asyncio.CancelledError):
            await leader

    async def test_cancelled_waiters_stay_cancelled(self) -> None:
        cache = ToolResultCache()
        release = asyncio.Event()

        async def slow() -> str:
            await release.wait()
            return "done"

        leader = asyncio.create_task(cache(InterceptorRequest(context=call(), call_next=slow)))
        await asyncio.sleep(0)
        waiter = asyncio.create_task(cache(InterceptorRequest(context=call(), call_next=slow)))
        await asyncio.sleep(0)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        release.set()
        assert await leader == "done"

    async def test_invalidation_and_result_copies(self) -> None:
        cache = ToolResultCache()
        result = CallToolResult(
            content=[types.TextContent(type="text", text="ok")],
            structured_content={"items": [1]},
            meta=None,
        )
        counter = Counter(result)
        first = await cache(InterceptorRequest(context=call(), call_next=counter))
        second = await cache(InterceptorRequest(context=call(), call_next=counter))
        assert first is result
        assert second == result
        assert second is not result
        assert second.structured_content is not result.structured_content
        await cache.invalidate("billing")
        await cache(InterceptorRequest(context=call(), call_next=counter))
        assert counter.calls == 1
        await cache.invalidate("crm")
        await cache(InterceptorRequest(context=call(), call_next=counter))
        assert counter.calls == 2
        await cache.invalidate()
        await cache(InterceptorRequest(context=call(), call_next=counter))
        assert counter.calls == 3

    async def test_serves_cached_results_through_the_runtime(self) -> None:
        adapter = FakeAdapter(
            tools=[mcp_tool("search", "Search", annotations={"readOnlyHint": True})]
        )
        cache = ToolResultCache(ToolResultCacheConfig(ttl=60))
        async with MCPRuntime(RuntimeConfig(interceptors=[cache])) as runtime:
            await runtime.register(
                RegisterServerRequest(
                    server_id="crm",
                    adapter_factory=lambda: adapter,
                    refresh=RefreshPolicy(on_register=True),
                )
            )
            request = ExecuteRequest(capability_id="crm:tool:search", arguments={"q": "x"})
            first = await runtime.execute(request)
            adapter.failures["call_tool"] = [ServerConnectionError("down")]
            assert await runtime.execute(request) == first
