"""The requests that `MCPRuntime` methods take.

Every public method of the runtime takes one request model. Requests are
immutable and validated when created: an invalid value raises
`pydantic.ValidationError` before the runtime is involved.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any, Self

from fastmcp import Client
from pydantic import Field, model_validator
from refresh_engine import RefreshMode, ResourceSelector

from ._internal.model import Flag, FrozenModel, NonEmptyText, PositiveInt, ServerId, Text
from .adapters import FastMCPTarget
from .contracts import AdapterFactory
from .models import Capability, CapabilityType, Tool
from .refresh import RefreshPolicy
from .resilience import ResiliencePolicy

type CapabilityFilter = Callable[[Capability], bool]
"""Decides whether a capability may be retrieved."""

type ToolFilter = Callable[[Tool], bool]
"""Decides whether a tool may be routed."""


class ServerRequest(FrozenModel):
    """Names a registered server."""

    server_id: ServerId
    """The ID of the server."""


class RegisterServerRequest(FrozenModel):
    """Registers a server, reached through FastMCP or through any `MCPAdapter`.

    Give exactly one of `target`, which the runtime connects to with a
    `fastmcp.Client`, and `adapter_factory`, which creates any `MCPAdapter`.

    Example:
        ```python
        await runtime.register(
            RegisterServerRequest(
                server_id="docs",
                target="https://example.com/mcp",
                client_options={"auth": "oauth", "timeout": 30},
                refresh=RefreshPolicy(on_register=True, interval=300.0),
            )
        )
        ```

    Raises:
        pydantic.ValidationError: If a value is invalid, neither or both of
            `target` and `adapter_factory` are given, or `client_options` are
            given without a target or with a prebuilt `fastmcp.Client`.
    """

    server_id: ServerId
    """A unique ID of 1 to 64 letters, digits, hyphens, or underscores, starting
    with a letter or digit."""

    target: FastMCPTarget | None = Field(default=None, repr=False)
    """A URL, a script path, an MCP configuration dictionary, an in-process
    `FastMCP` server, a transport, or a `fastmcp.Client` configured with its own
    authentication, headers, and handlers. Left out of the `repr`, since it may
    hold credentials."""

    client_options: Mapping[str, Any] = Field(default={}, repr=False)
    """Keyword arguments of the `fastmcp.Client` that each connection to `target`
    creates, such as `auth`, `timeout`, `roots`, or `sampling_handler`. Left out
    of the `repr`, since it may hold credentials."""

    adapter_factory: AdapterFactory | None = None
    """Creates the adapter of the server; it may be an async function. It is
    called on first use, and again after `reconnect` or a lost connection."""

    refresh: RefreshPolicy = RefreshPolicy()
    """When and how to refresh the capabilities of the server, including its
    refresh state store and event publisher."""

    resilience: ResiliencePolicy | None = None
    """The resilience policy of the server; the runtime's when `None`."""

    @model_validator(mode="after")
    def _one_connection(self) -> Self:
        if (self.target is None) == (self.adapter_factory is None):
            msg = "give exactly one of target and adapter_factory"
            raise ValueError(msg)
        if self.client_options and (self.target is None or isinstance(self.target, Client)):
            msg = (
                "client_options apply only to a target that is not a prebuilt "
                "fastmcp.Client; configure the client instead"
            )
            raise ValueError(msg)
        return self


class RefreshServersRequest(FrozenModel):
    """Refreshes registered servers, reconciling the registry with what they offer.

    Without `server_ids` or `resource_ids`, every registered server is refreshed.
    With `resource_ids`, the servers that hold those capabilities are.

    Raises:
        pydantic.ValidationError: If a value is invalid, both `server_ids` and
            `resource_ids` are given, or `mode` does not match the targets:
            `TARGETED` needs `resource_ids` or a `selector`, and they need
            `TARGETED`.
    """

    server_ids: tuple[ServerId, ...] | None = None
    """The servers to refresh; every registered server when `None`."""

    mode: RefreshMode | None = None
    """The refresh mode. When `None`, `TARGETED` if `resource_ids` or `selector`
    is given, otherwise `INCREMENTAL`, which refreshes what changed."""

    resource_ids: frozenset[NonEmptyText] = frozenset()
    """Capability IDs to refresh."""

    selector: ResourceSelector | None = None
    """A refresh-engine selector of the capabilities to refresh. Capabilities expose
    their `type` and `tags` to selectors, as in `TagSelector("tool", key="type")`."""

    metadata: Mapping[str, Any] = {}
    """Metadata of the refresh, passed to refresh-engine and its event handlers."""

    correlation_id: Text | None = None
    """An ID that correlates the refresh with the caller's own work, in refresh
    events and results."""

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if self.server_ids is not None and self.resource_ids:
            msg = "give server_ids or resource_ids, not both"
            raise ValueError(msg)
        targeted = bool(self.resource_ids) or self.selector is not None
        if self.mode is not None and (self.mode is RefreshMode.TARGETED) != targeted:
            msg = "RefreshMode.TARGETED needs resource_ids or a selector, and they need it"
            raise ValueError(msg)
        return self

    @property
    def refresh_mode(self) -> RefreshMode:
        """The refresh mode, with `mode`'s default applied."""
        if self.mode is not None:
            return self.mode
        if self.resource_ids or self.selector is not None:
            return RefreshMode.TARGETED
        return RefreshMode.INCREMENTAL


class RetrieveRequest(FrozenModel):
    """Ranks the known capabilities against a query, without calling any server.

    When nothing matches, the servers named in `refresh_servers` and the servers
    whose policy sets `on_query_miss` are refreshed concurrently, and retrieval
    runs again. When `server_id` is given, only that server is refreshed. A
    failed refresh is logged and does not fail the retrieval.

    Raises:
        pydantic.ValidationError: If a value is invalid.
    """

    query: Text
    """What the capability should do."""

    type: CapabilityType | None = None
    """Only consider capabilities of this type."""

    server_id: ServerId | None = None
    """Only consider capabilities of this server."""

    limit: PositiveInt = 20
    """The maximum number of capabilities to return."""

    where: CapabilityFilter | None = None
    """Only consider capabilities for which it returns `True`, for example
    `lambda c: isinstance(c, Tool) and c.read_only`."""

    include_unhealthy: Flag = False
    """Also consider capabilities of servers whose circuit is open. They are left
    out by default, because calling them fails without reaching the server until
    the circuit recovers."""

    refresh_servers: tuple[ServerId, ...] = ()
    """Servers to refresh on a miss, in addition to those whose policy sets
    `on_query_miss`."""


class CapabilityRequest(FrozenModel):
    """Names a capability."""

    capability_id: NonEmptyText
    """The ID of the capability, as in `docs:tool:search`."""


class ExecuteRequest(FrozenModel):
    """Calls a tool."""

    capability_id: NonEmptyText
    """The ID of the tool."""

    arguments: Mapping[str, Any] = Field(default={}, repr=False)
    """The tool arguments. Left out of the `repr`, since they may hold credentials."""


class ResourceTemplateRequest(FrozenModel):
    """Reads a resource of a resource template.

    The runtime expands the URI template with `arguments` before the server is
    called: every variable outside a trailing query expression is required,
    and names that the template does not use are rejected.
    """

    capability_id: NonEmptyText
    """The ID of the resource template."""

    arguments: Mapping[str, Text | tuple[Text, ...]] = Field(default={}, repr=False)
    """The values of the template variables; a tuple for list variables. Left out
    of the `repr`, since they may hold credentials."""


class PromptRequest(FrozenModel):
    """Renders a prompt. Required arguments are checked before the server is called."""

    capability_id: NonEmptyText
    """The ID of the prompt."""

    arguments: Mapping[str, Text] = Field(default={}, repr=False)
    """The prompt arguments; MCP prompt arguments are strings. Left out of the
    `repr`, since they may hold credentials."""


class ToolRequest(FrozenModel):
    """Wraps a tool as a `RoutedTool`."""

    capability_id: NonEmptyText
    """The ID of the tool."""

    name: NonEmptyText | None = None
    """The name shown to the model; the MCP tool name when `None`."""


class RouteToolsRequest(FrozenModel):
    """Finds the tools that best match a query, ready to show to a model.

    Tool names are the MCP tool names when `server_id` is given; otherwise they
    are prefixed with the server ID, as in `filesystem_read_text_file`, so tools
    of different servers never collide.
    """

    query: Text
    """What the tool should do, typically the latest user message."""

    server_id: ServerId | None = None
    """Only route the tools of this server."""

    limit: PositiveInt = 5
    """The maximum number of tools to return."""

    where: ToolFilter | None = None
    """Only route the tools for which it returns `True`, for example
    `lambda tool: not tool.destructive`."""

    include_unhealthy: Flag = False
    """Also route tools of servers whose circuit is open."""


class ResolveToolRequest(FrozenModel):
    """Finds the routed tool that a model called by name."""

    name: NonEmptyText
    """A name returned by `MCPRuntime.route_tools` with the same `server_id`: the
    MCP tool name when `server_id` is given, the server-prefixed name otherwise."""

    server_id: ServerId | None = None
    """The server that the tools were routed from, if any."""

    where: ToolFilter | None = None
    """Only resolve tools for which it returns `True`; pass the filter that
    `route_tools` used."""
