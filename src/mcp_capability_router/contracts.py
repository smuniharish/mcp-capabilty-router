"""Abstract base classes for adapters, registries, retrievers, and interceptors.

Every extension point is an `abc.ABC`: subclass it and implement its abstract methods.
Configurations check the objects they receive with `isinstance` and raise
`pydantic.ValidationError` for one that does not subclass the expected base class,
so a misconfigured runtime fails when it is configured instead of on first use.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import (
    AsyncGenerator,
    Awaitable,
    Callable,
    Collection,
    Iterable,
    Mapping,
    Sequence,
)
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from pydantic import InstanceOf

from ._internal.concurrency import gather_or_cancel
from ._internal.model import (
    FieldValidator,
    NonEmptyText,
    PositiveInt,
    ServerId,
    Text,
    mapping_of_text,
    sequence_of,
)

if TYPE_CHECKING:
    from mcp import types

    from .models import Capability, CapabilityType


class Operation(StrEnum):
    """An operation that the runtime performs on an MCP server."""

    CONNECT = "connect"
    """Open the connection of an adapter."""

    DISCOVER = "discover"
    """List the tools, resources, and prompts of a server."""

    CALL_TOOL = "call_tool"
    """Call a tool."""

    READ_RESOURCE = "read_resource"
    """Read a resource."""

    GET_PROMPT = "get_prompt"
    """Render a prompt."""


@dataclass(frozen=True, slots=True, kw_only=True)
class OperationContext:
    """Describes the operation that an interceptor wraps.

    Attributes:
        server_id: ID of the server that the operation targets.
        operation: The operation.
        capability: The capability being used, for tool calls, resource reads,
            and prompt renders.
        arguments: The arguments of a tool call or prompt render. Left out of
            the `repr`, since they may hold credentials.
    """

    server_id: str
    operation: Operation
    capability: Capability | None = None
    arguments: Mapping[str, Any] | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        """Validate the fields.

        Raises:
            pydantic.ValidationError: If a value is invalid.
        """
        _OPERATION_CONTEXT(self)


@dataclass(frozen=True, slots=True, kw_only=True)
class AdapterToolRequest:
    """Names an adapter tool and supplies its arguments."""

    name: str
    arguments: Mapping[str, Any] = field(repr=False)

    def __post_init__(self) -> None:
        """Validate the fields.

        Raises:
            pydantic.ValidationError: If a value is invalid.
        """
        _ADAPTER_TOOL_REQUEST(self)


@dataclass(frozen=True, slots=True, kw_only=True)
class AdapterPromptRequest:
    """Names an adapter prompt and supplies its arguments."""

    name: str
    arguments: Mapping[str, str] = field(repr=False)

    def __post_init__(self) -> None:
        """Validate the fields.

        Raises:
            pydantic.ValidationError: If a value is invalid.
        """
        _ADAPTER_PROMPT_REQUEST(self)


@dataclass(frozen=True, slots=True, kw_only=True)
class RegistryListRequest:
    """Selects registry entries by server, capability type, or both."""

    server_id: str | None = None
    type: CapabilityType | None = None

    def __post_init__(self) -> None:
        """Validate the fields; a type given as a string becomes a `CapabilityType`.

        Raises:
            pydantic.ValidationError: If a value is invalid.
        """
        _REGISTRY_LIST_REQUEST(self)


@dataclass(frozen=True, slots=True, kw_only=True)
class CandidateRetrievalRequest:
    """Ranks the given candidate capabilities for a query."""

    query: str = field(repr=False)
    candidates: Sequence[Capability] = field(repr=False)
    limit: int

    def __post_init__(self) -> None:
        """Validate the fields; `limit` must be a positive integer.

        Raises:
            pydantic.ValidationError: If a value is invalid.
        """
        _CANDIDATE_RETRIEVAL_REQUEST(self)


class MCPAdapter(ABC):
    """Connects the runtime to one MCP server.

    Listings use the MCP SDK types. `FastMCPAdapter` implements this class for any
    server that FastMCP can reach; subclass it to route capabilities from another
    source.
    """

    @abstractmethod
    async def connect(self) -> None:
        """Open the connection to the server."""

    @abstractmethod
    async def close(self) -> None:
        """Close the connection and release its resources."""

    @abstractmethod
    async def list_tools(self) -> Sequence[types.Tool]:
        """Return the tools that the server offers."""

    @abstractmethod
    async def list_resources(self) -> Sequence[types.Resource]:
        """Return the resources that the server offers."""

    @abstractmethod
    async def list_prompts(self) -> Sequence[types.Prompt]:
        """Return the prompts that the server offers."""

    async def list_resource_templates(self) -> Sequence[types.ResourceTemplate]:
        """Return the resource templates that the server offers; none by default.

        Resources of a template are read with `read_resource` once the runtime
        has expanded the template into a URI.
        """
        return []

    async def changes(self) -> AsyncGenerator[CapabilityType, None]:
        """Yield the kind of capability whose list the server announces as changed.

        The runtime watches the announcements of servers whose
        `RefreshPolicy.on_server_change` is set, and refreshes them in response.
        The iteration ends if the adapter cannot report changes, which is the
        default, and raises `ServerConnectionError` if the connection that
        carries them is lost.
        """
        return
        yield  # Makes this method an async generator that yields nothing.

    @abstractmethod
    async def call_tool(self, request: AdapterToolRequest) -> Any:
        """Call the requested tool and return its result."""

    @abstractmethod
    async def read_resource(self, uri: str) -> Any:
        """Read the resource at `uri` and return its contents."""

    @abstractmethod
    async def get_prompt(self, request: AdapterPromptRequest) -> Any:
        """Render the requested prompt and return the result."""


type AdapterFactory = Callable[[], MCPAdapter | Awaitable[MCPAdapter]]
"""Creates the adapter of a server; a plain function or an async function."""


class CapabilityRegistry(ABC):
    """Stores the capability metadata of every registered server.

    `InMemoryRegistry` is the default. Subclass it to keep metadata in a database
    shared by several processes; `mcp_capability_router.testing` provides a contract
    test suite for implementations.
    """

    @abstractmethod
    async def upsert_many(self, capabilities: Iterable[Capability]) -> None:
        """Insert or replace `capabilities`, keyed by `capability_id`."""

    @abstractmethod
    async def remove(self, capability_id: str) -> None:
        """Remove one capability; do nothing if it is not stored."""

    @abstractmethod
    async def remove_server(self, server_id: str) -> None:
        """Remove every capability of the server `server_id`."""

    @abstractmethod
    async def get(self, capability_id: str) -> Capability | None:
        """Return the capability `capability_id`, or `None` if it is not stored."""

    async def get_many(self, capability_ids: Iterable[str]) -> dict[str, Capability]:
        """Return the stored capabilities among `capability_ids`, by ID.

        IDs that are not stored are absent from the result. The default
        implementation calls `get` concurrently for each distinct ID; override it
        to fetch every capability in one round trip.
        """
        ids = list(dict.fromkeys(capability_ids))
        found = await gather_or_cancel(*(self.get(capability_id) for capability_id in ids))
        return {
            capability_id: capability
            for capability_id, capability in zip(ids, found, strict=True)
            if capability is not None
        }

    @abstractmethod
    async def list(self, request: RegistryListRequest | None = None) -> Sequence[Capability]:
        """Return the stored capabilities, optionally filtered by server and type.

        Retrieval passes its server and type filters here, so an implementation
        backed by a database should answer them from an index rather than read
        every capability.
        """

    async def close(self) -> None:  # noqa: B027
        """Release the resources of the registry; does nothing by default."""


class CapabilityRetriever(ABC):
    """Ranks candidate capabilities against a query.

    `LoomRetriever` is the default. Subclass this class to rank capabilities
    with another search engine.
    """

    @abstractmethod
    async def retrieve(self, request: CandidateRetrievalRequest) -> list[Capability]:
        """Return at most `limit` of `candidates`, best match first."""

    async def forget(self, capability_ids: Collection[str]) -> None:  # noqa: B027
        """Drop the indexed data of capabilities removed from the registry.

        The runtime calls it after the registry removes capabilities. Candidates
        always come from the registry, so a retriever that keeps no index, or
        drops stale entries on its own, can leave it as is; it does nothing by
        default.
        """

    async def close(self) -> None:  # noqa: B027
        """Release the resources of the retriever; does nothing by default."""


type CallNext = Callable[[], Awaitable[Any]]
"""Runs the rest of the pipeline and returns the result of the operation."""


@dataclass(frozen=True, slots=True, kw_only=True)
class InterceptorRequest:
    """Carries the operation context and the next pipeline step."""

    context: OperationContext
    call_next: CallNext = field(repr=False)

    def __post_init__(self) -> None:
        """Validate the fields.

        Raises:
            pydantic.ValidationError: If a value is invalid.
        """
        _INTERCEPTOR_REQUEST(self)


class Interceptor(ABC):
    """Wraps every operation that the runtime performs on a server.

    An interceptor receives the operation context and a `call_next` function, and
    must return the result of `await call_next()`, return another result, or raise.
    Interceptors run in order, inside the concurrency limits and outside the circuit
    breaker, so they observe each operation once, however many attempts it takes.

    The runtime also accepts a plain async function with the same signature; see
    `InterceptorLike`.

    Example:
        ```python
        class Audit(Interceptor):
            async def __call__(self, request: InterceptorRequest):
                print(f"{request.context.operation} on {request.context.server_id}")
                return await request.call_next()
        ```
    """

    @abstractmethod
    async def __call__(self, request: InterceptorRequest, /) -> Any:
        """Run the operation by awaiting the next pipeline step."""


type InterceptorFunction = Callable[[InterceptorRequest], Awaitable[Any]]
"""An async function that wraps an operation like `Interceptor.__call__`."""

type InterceptorLike = Interceptor | InterceptorFunction
"""An `Interceptor` instance or an async function with the same signature."""


def _operation_context_fields() -> dict[str, Any]:
    from .models import Capability

    return {
        "server_id": ServerId,
        "operation": Operation,
        "capability": InstanceOf[Capability] | None,
        "arguments": InstanceOf[Mapping] | None,
    }


def _registry_list_fields() -> dict[str, Any]:
    from .models import CapabilityType

    return {"server_id": ServerId | None, "type": CapabilityType | None}


def _candidate_retrieval_fields() -> dict[str, Any]:
    from .models import Capability

    return {"query": Text, "candidates": sequence_of(Capability), "limit": PositiveInt}


def _interceptor_fields() -> dict[str, Any]:
    return {"context": InstanceOf[OperationContext], "call_next": Callable[[], Any]}


def _adapter_tool_fields() -> dict[str, Any]:
    return {"name": NonEmptyText, "arguments": InstanceOf[Mapping]}


_OPERATION_CONTEXT = FieldValidator("OperationContext", _operation_context_fields)
_ADAPTER_TOOL_REQUEST = FieldValidator("AdapterToolRequest", _adapter_tool_fields)
_ADAPTER_PROMPT_REQUEST = FieldValidator(
    "AdapterPromptRequest", lambda: {"name": NonEmptyText, "arguments": mapping_of_text()}
)
_REGISTRY_LIST_REQUEST = FieldValidator("RegistryListRequest", _registry_list_fields)
_CANDIDATE_RETRIEVAL_REQUEST = FieldValidator(
    "CandidateRetrievalRequest", _candidate_retrieval_fields
)
_INTERCEPTOR_REQUEST = FieldValidator("InterceptorRequest", _interceptor_fields)
