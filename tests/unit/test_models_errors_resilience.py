from __future__ import annotations

import asyncio
from dataclasses import FrozenInstanceError

import pytest
from aiolimiter import AsyncLimiter
from purgatory import AsyncCircuitBreakerFactory
from pydantic import ValidationError
from refresh_engine import RefreshRequest, RefreshResult, RefreshStatus
from tenacity import AsyncRetrying, stop_after_attempt

from mcp_capability_router import (
    AuthenticationError,
    AuthorizationError,
    CapabilityNotFoundError,
    CapabilityType,
    CapabilityTypeError,
    ConfigurationError,
    DiscoveryError,
    FailureCategory,
    InvalidRequestError,
    MCPCapabilityRouterError,
    Prompt,
    PromptArgument,
    PromptRetrievalError,
    ProtocolError,
    RateLimitError,
    RefreshError,
    RefreshFailure,
    ResiliencePolicy,
    Resource,
    ResourceReadError,
    RetrieveRequest,
    RuntimeClosedError,
    ServerConnectionError,
    ServerError,
    ServerNotFoundError,
    ServerRequest,
    ServerUnavailableError,
    Tool,
    ToolExecutionError,
    capability_server_id,
    categorize_failure,
    is_retryable,
)
from mcp_capability_router._internal.ids import make_id
from mcp_capability_router._internal.naming import (
    qualified_tool_name,
    split_qualified_tool_name,
)


def failed_result() -> RefreshResult:
    from datetime import UTC, datetime

    now = datetime.now(UTC)
    return RefreshResult(
        refresh_id="r1",
        request=RefreshRequest(),
        status=RefreshStatus.FAILED,
        started_at=now,
        completed_at=now,
        duration=0.0,
    )


class TestModels:
    def test_capability_ids_combine_server_type_and_name(self) -> None:
        assert make_id("fs", CapabilityType.TOOL, "read") == "fs:tool:read"
        assert (
            make_id("fs", CapabilityType.RESOURCE, "file:///a.txt") == "fs:resource:file:///a.txt"
        )
        assert make_id("fs", "prompt", "plan") == "fs:prompt:plan"  # type: ignore[arg-type]

    @pytest.mark.parametrize(
        ("capability_id", "server_id"),
        [
            ("fs:tool:read", "fs"),
            ("fs:resource:file:///a.txt", "fs"),
            ("fs", "fs"),
            ("", ""),
        ],
    )
    def test_capability_server_id_is_the_first_part(
        self, capability_id: str, server_id: str
    ) -> None:
        assert capability_server_id(capability_id) == server_id

    def test_subclasses_set_their_type(self) -> None:
        tool = Tool(capability_id="s:tool:t", server_id="s", name="t")
        resource = Resource(capability_id="s:resource:u", server_id="s", name="u", uri="u")
        prompt = Prompt(capability_id="s:prompt:p", server_id="s", name="p")
        assert (tool.type, resource.type, prompt.type) == (
            CapabilityType.TOOL,
            CapabilityType.RESOURCE,
            CapabilityType.PROMPT,
        )
        assert tool.input_schema == {"type": "object", "properties": {}}
        assert tool.output_schema is None
        assert resource.mime_type is None
        assert prompt.arguments == ()

    def test_records_are_immutable_and_hashable_despite_mappings(self) -> None:
        tool = Tool(
            capability_id="s:tool:t",
            server_id="s",
            name="t",
            metadata={"annotations": {"read_only_hint": True}},
            input_schema={"type": "object"},
        )
        assert {tool, tool} == {tool}
        with pytest.raises(FrozenInstanceError):
            tool.name = "other"  # type: ignore[misc]

    @pytest.mark.parametrize(
        ("annotations", "hints"),
        [
            (None, (False, True, False, True)),
            ({}, (False, True, False, True)),
            ("not a mapping", (False, True, False, True)),
            ({"read_only_hint": True}, (True, False, True, True)),
            (
                {"destructive_hint": False, "idempotent_hint": True, "open_world_hint": False},
                (False, False, True, False),
            ),
            ({"read_only_hint": "yes", "destructive_hint": 0}, (False, True, False, True)),
        ],
    )
    def test_tool_hints_apply_the_mcp_defaults(
        self, annotations: object, hints: tuple[bool, bool, bool, bool]
    ) -> None:
        metadata = {} if annotations is None else {"annotations": annotations}
        tool = Tool(capability_id="s:tool:t", server_id="s", name="t", metadata=metadata)
        assert (tool.read_only, tool.destructive, tool.idempotent, tool.open_world) == hints

    def test_prompt_arguments_describe_requirements(self) -> None:
        argument = PromptArgument(name="topic", description="What", required=True)
        prompt = Prompt(capability_id="s:prompt:p", server_id="s", name="p", arguments=(argument,))
        assert prompt.arguments[0].required is True


class TestErrors:
    def test_hierarchy_mirrors_builtin_semantics(self) -> None:
        assert issubclass(ConfigurationError, ValueError)
        assert issubclass(ServerNotFoundError, LookupError)
        assert issubclass(CapabilityNotFoundError, LookupError)
        assert issubclass(CapabilityTypeError, TypeError)
        assert issubclass(RuntimeClosedError, RuntimeError)
        assert issubclass(DiscoveryError, ProtocolError)
        for error in (
            ServerConnectionError,
            AuthenticationError,
            AuthorizationError,
            ServerUnavailableError,
            RateLimitError,
            ProtocolError,
            InvalidRequestError,
            ToolExecutionError,
            ResourceReadError,
            PromptRetrievalError,
        ):
            assert issubclass(error, ServerError)
            assert issubclass(error, MCPCapabilityRouterError)

    def test_refresh_error_keeps_the_result(self) -> None:
        result = failed_result()
        error = RefreshError(RefreshFailure(message="failed", result=result))
        assert error.result is result
        assert str(error) == "failed"


class TestFailureClassification:
    @pytest.mark.parametrize(
        ("error", "category"),
        [
            (AuthenticationError(), FailureCategory.AUTHENTICATION_FAILURE),
            (AuthorizationError(), FailureCategory.AUTHORIZATION_FAILURE),
            (RateLimitError(), FailureCategory.RATE_LIMITED),
            (ServerUnavailableError(), FailureCategory.SERVER_UNAVAILABLE),
            (ProtocolError(), FailureCategory.PROTOCOL_FAILURE),
            (DiscoveryError(), FailureCategory.PROTOCOL_FAILURE),
            (InvalidRequestError(), FailureCategory.INVALID_REQUEST),
            (ConfigurationError(), FailureCategory.INVALID_REQUEST),
            (ServerNotFoundError(), FailureCategory.INVALID_REQUEST),
            (CapabilityTypeError(), FailureCategory.INVALID_REQUEST),
            (RuntimeClosedError(), FailureCategory.INVALID_REQUEST),
            (CapabilityNotFoundError(), FailureCategory.CAPABILITY_NOT_FOUND),
            (ToolExecutionError(), FailureCategory.TOOL_EXECUTION_FAILURE),
            (ResourceReadError(), FailureCategory.RESOURCE_READ_FAILURE),
            (PromptRetrievalError(), FailureCategory.PROMPT_RETRIEVAL_FAILURE),
            (ServerConnectionError(), FailureCategory.CONNECTION_FAILURE),
            (ConnectionResetError(), FailureCategory.CONNECTION_FAILURE),
            (TimeoutError(), FailureCategory.TIMEOUT),
            (ServerError(), FailureCategory.UNKNOWN),
            (ValueError(), FailureCategory.UNKNOWN),
        ],
    )
    def test_categories(self, error: Exception, category: FailureCategory) -> None:
        assert categorize_failure(error) is category

    def test_refresh_errors_are_categorized_by_their_cause(self) -> None:
        with_cause = RefreshError(RefreshFailure(message="failed", result=failed_result()))
        with_cause.__cause__ = AuthenticationError()
        assert categorize_failure(with_cause) is FailureCategory.AUTHENTICATION_FAILURE
        assert categorize_failure(
            RefreshError(RefreshFailure(message="failed", result=failed_result()))
        ) is (FailureCategory.UNKNOWN)

    @pytest.mark.parametrize(
        "error",
        [
            AuthenticationError(),
            AuthorizationError(),
            InvalidRequestError(),
            ConfigurationError(),
            ServerNotFoundError(),
            RuntimeClosedError(),
            CapabilityNotFoundError(),
            ProtocolError(),
            ToolExecutionError(),
            ResourceReadError(),
            PromptRetrievalError(),
            ServerError(),
            ValueError(),
            asyncio.CancelledError(),
            KeyboardInterrupt(),
            SystemExit(),
        ],
    )
    def test_not_retryable(self, error: BaseException) -> None:
        assert is_retryable(error) is False

    @pytest.mark.parametrize(
        "error",
        [
            ServerConnectionError(),
            TimeoutError(),
            RateLimitError(),
            ServerUnavailableError(),
            ConnectionResetError(),
        ],
    )
    def test_retryable(self, error: Exception) -> None:
        assert is_retryable(error) is True


class TestResiliencePolicy:
    def test_defaults_protect_nothing_beyond_circuits(self) -> None:
        policy = ResiliencePolicy()
        assert policy.operation_timeout is None
        assert policy.retry is None
        assert policy.retry_unsafe_tools is False
        assert policy.rate_limiter is None
        assert policy.circuit_breaker is None
        assert policy.max_concurrency is None

    def test_accepts_the_libraries_objects(self) -> None:
        limiter = AsyncLimiter(10, 1)
        breakers = AsyncCircuitBreakerFactory()
        retry = AsyncRetrying(stop=stop_after_attempt(2))
        policy = ResiliencePolicy(
            operation_timeout=1.5,
            retry=retry,
            retry_unsafe_tools=True,
            rate_limiter=limiter,
            circuit_breaker=breakers,
            max_concurrency=2,
        )
        assert (policy.retry, policy.rate_limiter, policy.circuit_breaker) == (
            retry,
            limiter,
            breakers,
        )

    @pytest.mark.parametrize(
        "options",
        [
            {"operation_timeout": 0},
            {"operation_timeout": -1.0},
            {"operation_timeout": float("inf")},
            {"operation_timeout": float("nan")},
            {"operation_timeout": "5"},
            {"retry": "three times"},
            {"retry_unsafe_tools": 1},
            {"rate_limiter": 10},
            {"circuit_breaker": object()},
            {"max_concurrency": 0},
            {"max_concurrency": True},
            {"max_concurrency": 2.5},
            {"unknown": 1},
        ],
    )
    def test_rejects_invalid_values(self, options: dict[str, object]) -> None:
        with pytest.raises(ValidationError):
            ResiliencePolicy(**options)  # type: ignore[arg-type]

    def test_is_frozen_and_derivable(self) -> None:
        policy = ResiliencePolicy(operation_timeout=10.0)
        with pytest.raises(ValidationError):
            policy.operation_timeout = 5.0  # type: ignore[misc]
        derived = policy.model_copy(update={"max_concurrency": 3})
        assert (derived.operation_timeout, derived.max_concurrency) == (10.0, 3)
        assert policy.max_concurrency is None


class TestNaming:
    @pytest.mark.parametrize("server_id", ["a", "fs", "Git-2", "x_y", "9" * 64])
    def test_valid_server_ids(self, server_id: str) -> None:
        assert ServerRequest(server_id=server_id).server_id == server_id

    @pytest.mark.parametrize(
        "server_id", ["", "_x", "-x", "a:b", "a b", "a.b", "é", "9" * 65, 42, None]
    )
    def test_invalid_server_ids(self, server_id: object) -> None:
        with pytest.raises(ValidationError, match="server_id"):
            ServerRequest(server_id=server_id)  # type: ignore[arg-type]

    @pytest.mark.parametrize("limit", [1, 5, 10_000])
    def test_valid_limits(self, limit: int) -> None:
        assert RetrieveRequest(query="q", limit=limit).limit == limit

    @pytest.mark.parametrize("limit", [0, -1, True, 2.5, "3", None])
    def test_invalid_limits(self, limit: object) -> None:
        with pytest.raises(ValidationError, match="limit"):
            RetrieveRequest(query="q", limit=limit)  # type: ignore[arg-type]

    def test_qualified_names_round_trip_and_report_ambiguity(self) -> None:
        assert qualified_tool_name("fs", "read_file") == "fs_read_file"
        assert split_qualified_tool_name("fs_read_file", ["fs", "git"]) == [("fs", "read_file")]
        assert split_qualified_tool_name("a_b_x", ["a", "a_b"]) == [
            ("a", "b_x"),
            ("a_b", "x"),
        ]
        assert split_qualified_tool_name("fs_", ["fs"]) == []
        assert split_qualified_tool_name("other", ["fs"]) == []
