from __future__ import annotations

from typing import Any

import pytest
from fastmcp import Client
from pydantic import ValidationError
from refresh_engine import RefreshMode, TagSelector

from mcp_capability_router import (
    AdapterPromptRequest,
    AdapterToolRequest,
    CacheSetRequest,
    CandidateRetrievalRequest,
    FastMCPConfig,
    Interceptor,
    InterceptorRequest,
    Operation,
    OperationContext,
    PromptRequest,
    RefreshServersRequest,
    RegisterServerRequest,
    RetrieveRequest,
    RouteToolsRequest,
    RuntimeConfig,
)
from tests.support import FakeAdapter, demo_server


class TestRegisterServerRequest:
    def test_accepts_a_target_with_options_or_a_factory(self) -> None:
        RegisterServerRequest(
            server_id="docs", target="https://example.com/mcp", client_options={"timeout": 5}
        )
        RegisterServerRequest(server_id="docs", target=Client(demo_server()))
        RegisterServerRequest(server_id="docs", adapter_factory=FakeAdapter)

    @pytest.mark.parametrize(
        ("fields", "message"),
        [
            ({}, "exactly one of target and adapter_factory"),
            (
                {"target": "https://example.com/mcp", "adapter_factory": FakeAdapter},
                "exactly one of target and adapter_factory",
            ),
            ({"adapter_factory": FakeAdapter, "client_options": {"timeout": 5}}, "client_options"),
            ({"target": Client(demo_server()), "client_options": {"timeout": 5}}, "client_options"),
            ({"server_id": "bad id", "adapter_factory": FakeAdapter}, "server_id"),
            ({"adapter_factory": object()}, "adapter_factory"),
        ],
    )
    def test_rejects_invalid_connections(self, fields: dict[str, Any], message: str) -> None:
        values: dict[str, Any] = {"server_id": "docs", **fields}
        with pytest.raises(ValidationError, match=message):
            RegisterServerRequest(**values)

    def test_keeps_credentials_out_of_errors_and_reprs(self) -> None:
        secret = "Bearer s3cr3t"
        options = {"headers": {"Authorization": secret}}
        with pytest.raises(ValidationError) as error:
            RegisterServerRequest(
                server_id="bad id", target=f"https://u:{secret}@x/mcp", client_options=options
            )
        assert "s3cr3t" not in str(error.value)
        request = RegisterServerRequest(
            server_id="docs", target=f"https://u:{secret}@x/mcp", client_options=options
        )
        assert "s3cr3t" not in repr(request)
        assert "s3cr3t" not in repr(FastMCPConfig(target="https://x/mcp", client_options=options))


class TestRefreshServersRequest:
    @pytest.mark.parametrize(
        ("fields", "mode"),
        [
            ({}, RefreshMode.INCREMENTAL),
            ({"mode": RefreshMode.FULL}, RefreshMode.FULL),
            ({"resource_ids": frozenset({"a:tool:x"})}, RefreshMode.TARGETED),
            ({"selector": TagSelector("tool", key="type")}, RefreshMode.TARGETED),
        ],
    )
    def test_refresh_mode(self, fields: dict[str, Any], mode: RefreshMode) -> None:
        assert RefreshServersRequest(**fields).refresh_mode is mode

    @pytest.mark.parametrize(
        ("fields", "message"),
        [
            (
                {"server_ids": ("a",), "resource_ids": frozenset({"a:tool:x"})},
                "server_ids or resource_ids",
            ),
            ({"mode": RefreshMode.TARGETED}, "TARGETED"),
            ({"mode": RefreshMode.FULL, "resource_ids": frozenset({"a:tool:x"})}, "TARGETED"),
            ({"mode": RefreshMode.INCREMENTAL, "selector": TagSelector("tool")}, "TARGETED"),
            ({"resource_ids": frozenset({""})}, "resource_ids"),
            ({"server_ids": ("bad id",)}, "server_ids"),
        ],
    )
    def test_rejects_inconsistent_targets(self, fields: dict[str, Any], message: str) -> None:
        with pytest.raises(ValidationError, match=message):
            RefreshServersRequest(**fields)


@pytest.mark.parametrize("model", [RetrieveRequest, RouteToolsRequest])
@pytest.mark.parametrize("limit", [0, -1, True, "5"])
def test_limits_must_be_positive_integers(
    model: type[RetrieveRequest | RouteToolsRequest], limit: Any
) -> None:
    with pytest.raises(ValidationError, match="limit"):
        model(query="x", limit=limit)


@pytest.mark.parametrize("model", [RetrieveRequest, RouteToolsRequest])
def test_filters_must_be_callable(model: type[RetrieveRequest | RouteToolsRequest]) -> None:
    with pytest.raises(ValidationError, match="where"):
        model(query="x", where=42)


def test_prompt_arguments_must_be_strings() -> None:
    arguments: dict[str, Any] = {"text": 3}
    with pytest.raises(ValidationError, match="arguments"):
        PromptRequest(capability_id="s:prompt:p", arguments=arguments)


def test_extension_requests_hide_sensitive_values_in_repr() -> None:
    secret = "sensitive-value"
    context = OperationContext(
        server_id="s", operation=Operation.CALL_TOOL, arguments={"secret": secret}
    )

    async def next_call() -> None:
        pass

    requests = (
        AdapterToolRequest(name="t", arguments={"secret": secret}),
        AdapterPromptRequest(name="p", arguments={"secret": secret}),
        CacheSetRequest(key="s:key", value=secret, ttl=60),
        CandidateRetrievalRequest(query=secret, candidates=[], limit=1),
        InterceptorRequest(context=context, call_next=next_call),
    )
    assert all(secret not in repr(request) for request in requests)


class TestRuntimeConfig:
    def test_accepts_interceptor_instances_and_async_functions(self) -> None:
        class Passthrough(Interceptor):
            async def __call__(self, request: InterceptorRequest, /) -> Any:
                return await request.call_next()

        async def audit(request: InterceptorRequest) -> Any:
            return await request.call_next()

        instance = Passthrough()
        assert RuntimeConfig(interceptors=(instance, audit)).interceptors == (instance, audit)

    @pytest.mark.parametrize("interceptor", [object(), lambda context, call_next: call_next()])
    def test_rejects_other_interceptors(self, interceptor: object) -> None:
        with pytest.raises(ValidationError, match="interceptor"):
            RuntimeConfig(interceptors=(interceptor,))

    def test_rejects_invalid_concurrency(self) -> None:
        with pytest.raises(ValidationError, match="max_concurrency"):
            RuntimeConfig(max_concurrency=0)
