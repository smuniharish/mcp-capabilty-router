from __future__ import annotations

import math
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
    CapabilityType,
    FastMCPConfig,
    InMemoryResultCacheStoreConfig,
    Interceptor,
    InterceptorRequest,
    MCPRuntime,
    Operation,
    OperationContext,
    PromptRequest,
    RefreshServersRequest,
    RegisterServerRequest,
    RegistryListRequest,
    RetrieveRequest,
    RoutedToolConfig,
    RouteToolsRequest,
    RuntimeConfig,
)
from tests.support import FakeAdapter, demo_server, prompt, tool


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


class TestExtensionRequests:
    """The dataclass requests of the extension points reject invalid values on creation."""

    @staticmethod
    def build(model: type, **fields: Any) -> Any:
        tools = [tool("s", "t")]
        defaults: dict[type, dict[str, Any]] = {
            CandidateRetrievalRequest: {"query": "q", "candidates": tools, "limit": 1},
            CacheSetRequest: {"key": "s:k", "value": None, "ttl": 1.0},
            InMemoryResultCacheStoreConfig: {},
            RegistryListRequest: {},
            AdapterToolRequest: {"name": "t", "arguments": {}},
            AdapterPromptRequest: {"name": "p", "arguments": {}},
            OperationContext: {"server_id": "s", "operation": Operation.CALL_TOOL},
        }
        return model(**{**defaults[model], **fields})

    @pytest.mark.parametrize(
        ("model", "name", "valid"),
        [
            (CandidateRetrievalRequest, "limit", [1, 10**9]),
            (InMemoryResultCacheStoreConfig, "max_entries", [1, 10**9]),
            (CacheSetRequest, "ttl", [1e-9, 1, 1e9]),
        ],
    )
    def test_accepts_positive_finite_numbers(
        self, model: type, name: str, valid: list[float]
    ) -> None:
        assert [getattr(self.build(model, **{name: value}), name) for value in valid] == valid

    @pytest.mark.parametrize(
        ("model", "name"),
        [
            (CandidateRetrievalRequest, "limit"),
            (InMemoryResultCacheStoreConfig, "max_entries"),
            (CacheSetRequest, "ttl"),
        ],
    )
    @pytest.mark.parametrize(
        "value", [0, -1, True, False, "5", None, math.nan, math.inf, -math.inf]
    )
    def test_rejects_invalid_numbers(self, model: type, name: str, value: Any) -> None:
        with pytest.raises(ValidationError, match=name):
            self.build(model, **{name: value})

    @pytest.mark.parametrize(
        ("model", "fields"),
        [
            (CandidateRetrievalRequest, {"limit": 1.5}),
            (InMemoryResultCacheStoreConfig, {"max_entries": 2.0}),
            (CandidateRetrievalRequest, {"candidates": "tools"}),
            (CandidateRetrievalRequest, {"candidates": [object()]}),
            (CandidateRetrievalRequest, {"candidates": {tool("s", "t")}}),
            (CandidateRetrievalRequest, {"query": 3}),
            (CacheSetRequest, {"key": ""}),
            (CacheSetRequest, {"key": 3}),
            (RegistryListRequest, {"server_id": "bad id"}),
            (RegistryListRequest, {"type": "widget"}),
            (AdapterToolRequest, {"name": ""}),
            (AdapterToolRequest, {"arguments": [("a", 1)]}),
            (AdapterPromptRequest, {"arguments": {"a": 1}}),
            (AdapterPromptRequest, {"arguments": "a=1"}),
            (OperationContext, {"server_id": ""}),
            (OperationContext, {"operation": "teleport"}),
            (OperationContext, {"capability": "s:tool:t"}),
            (OperationContext, {"arguments": ["a"]}),
        ],
    )
    def test_rejects_invalid_values(self, model: type, fields: dict[str, Any]) -> None:
        with pytest.raises(ValidationError, match=next(iter(fields))):
            self.build(model, **fields)

    def test_rejects_invalid_interceptor_requests(self) -> None:
        context = self.build(OperationContext)
        with pytest.raises(ValidationError, match="context"):
            InterceptorRequest(context=object(), call_next=lambda: None)  # pyrefly: ignore
        with pytest.raises(ValidationError, match="call_next"):
            InterceptorRequest(context=context, call_next=42)  # pyrefly: ignore

    @pytest.mark.parametrize(
        "model", [CandidateRetrievalRequest, CacheSetRequest, AdapterToolRequest]
    )
    def test_rejects_missing_and_unknown_fields(self, model: type) -> None:
        with pytest.raises(TypeError):
            model()
        with pytest.raises(TypeError, match="unexpected"):
            self.build(model, extra=1)

    def test_normalizes_enumeration_values(self) -> None:
        assert self.build(RegistryListRequest, type="tool").type is CapabilityType.TOOL
        assert self.build(OperationContext, operation="connect").operation is Operation.CONNECT

    def test_checks_collections_without_copying_them(self) -> None:
        candidates = (tool("s", "t"),)
        arguments = {"a": "b"}
        assert self.build(CandidateRetrievalRequest, candidates=candidates).candidates is (
            candidates
        )
        assert self.build(AdapterPromptRequest, arguments=arguments).arguments is arguments

    def test_keeps_values_out_of_errors(self) -> None:
        with pytest.raises(ValidationError) as error:
            self.build(AdapterPromptRequest, arguments={"token": 12345678})
        with pytest.raises(ValidationError) as ttl:
            self.build(CacheSetRequest, key="s:secret-key", ttl=-987654)
        assert "12345678" not in str(error.value)
        assert "987654" not in str(ttl.value)

    def test_routed_tool_configs_are_checked(self) -> None:
        capability = tool("s", "t")
        runtime = MCPRuntime()
        assert RoutedToolConfig(name="t", capability=capability, runtime=runtime).name == "t"
        for fields in (
            {"name": ""},
            {"capability": prompt("s", "p")},
            {"runtime": object()},
        ):
            values: dict[str, Any] = {
                "name": "t",
                "capability": capability,
                "runtime": runtime,
                **fields,
            }
            with pytest.raises(ValidationError, match=next(iter(fields))):
                RoutedToolConfig(**values)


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
