"""The capability routing runtime."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import inspect
import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Self, cast

import refresh_engine
from refresh_engine import (
    AsyncEventPublisher,
    AsyncScheduler,
    EventHandlerLike,
    EventPublisher,
    MetricsEventHandler,
    RefreshEngine,
    RefreshEngineConfig,
    RefreshRequest,
    RefreshResult,
    RefreshStatus,
    StateStore,
    TriggerSource,
)

from ._internal.discovery import discover_capabilities
from ._internal.ids import make_id
from ._internal.metrics import ServerScopedSink
from ._internal.naming import qualified_tool_name, split_qualified_tool_name
from ._internal.pipeline import OperationPipeline
from ._internal.servers import ServerHandle
from ._internal.sources import CapabilitySource, RegistryOperation
from ._internal.templates import expand_template
from ._internal.translation import redact_secrets
from .adapters import FastMCPAdapter, FastMCPConfig
from .config import RuntimeConfig
from .contracts import (
    AdapterFactory,
    AdapterPromptRequest,
    AdapterToolRequest,
    CandidateRetrievalRequest,
    CapabilityRegistry,
    CapabilityRetriever,
    MCPAdapter,
    Operation,
    OperationContext,
    RegistryListRequest,
)
from .errors import (
    CapabilityNotFoundError,
    CapabilityTypeError,
    ConfigurationError,
    InvalidRequestError,
    RefreshError,
    RefreshFailure,
    RuntimeClosedError,
    ServerConnectionError,
    ServerNotFoundError,
)
from .inputs import (
    CapabilityFilter,
    CapabilityRequest,
    ExecuteRequest,
    PromptRequest,
    RefreshServersRequest,
    RegisterServerRequest,
    ResolveToolRequest,
    ResourceTemplateRequest,
    RetrieveRequest,
    RouteToolsRequest,
    ServerRequest,
    ToolFilter,
    ToolRequest,
)
from .models import (
    Capability,
    CapabilityType,
    HealthState,
    Prompt,
    Resource,
    ResourceTemplate,
    Tool,
    capability_server_id,
)
from .registry import InMemoryRegistry
from .resilience import is_retryable
from .retrieval import LoomRetriever
from .tools import RoutedTool, RoutedToolConfig

if TYPE_CHECKING:
    from collections.abc import (
        AsyncIterable,
        Awaitable,
        Callable,
        Collection,
        Mapping,
        Sequence,
    )

    from fastmcp import FastMCP

    from .gateway import GatewayConfig
    from .refresh import RefreshEventSource, RefreshPolicy
    from .resilience import ResiliencePolicy

logger = logging.getLogger("mcp_capability_router")

# Delays before listening again to a server whose announcements failed.
_LISTEN_RETRY_DELAY = 1.0
_LISTEN_RETRY_MAX_DELAY = 30.0


@dataclass(slots=True)
class _Server:
    """A registered server and everything that its registration owns.

    The entry stays in `MCPRuntime._servers`, reserving its ID, until it is
    disposed. It is `active` until an unregistration or a shutdown begins. The
    lock serializes the setup of the registration with its disposal.
    """

    handle: ServerHandle
    policy: RefreshPolicy
    source: CapabilitySource
    engine: RefreshEngine
    stack: contextlib.AsyncExitStack
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    active: bool = True
    disposed: bool = False


async def _cancel(task: asyncio.Task[None]) -> None:
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


async def _relay_changes(
    server_id: str,
    adapter: MCPAdapter,
    retired: asyncio.Event,
    changes: asyncio.Queue[None],
    heard: Callable[[], None],
) -> None:
    """Queue one item for each announcement of `adapter` until it is retired.

    An adapter whose announcements end, because it cannot announce changes or
    its stream ended, or fail permanently is not listened to again; its
    successor is.

    Raises:
        Exception: A transient failure of the announcements (`is_retryable`).
    """

    async def relay() -> None:
        try:
            async with contextlib.aclosing(adapter.changes()) as announcements:
                async for _ in announcements:
                    heard()
                    changes.put_nowait(None)
        except Exception as error:
            if is_retryable(error):
                raise
            logger.warning(
                "The changes of server %r cannot be watched until it reconnects: %s",
                server_id,
                error,
            )
        await retired.wait()

    relaying = asyncio.create_task(relay(), name=f"mcp-capability-router:{server_id}:relay")
    replaced = asyncio.create_task(
        retired.wait(), name=f"mcp-capability-router:{server_id}:relay-retired"
    )
    try:
        await asyncio.wait((relaying, replaced), return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in (relaying, replaced):
            task.cancel()
        await asyncio.gather(relaying, replaced, return_exceptions=True)
    if not relaying.cancelled() and (error := relaying.exception()) is not None:
        raise error


def _unsubscribe(publisher: EventPublisher, handler: EventHandlerLike) -> None:
    with contextlib.suppress(Exception):
        publisher.unsubscribe(handler)


def _present(**values: Any) -> dict[str, Any]:
    """The values that are not `None`, so that the defaults of the others apply."""
    return {key: value for key, value in values.items() if value is not None}


def _tool_filter(where: ToolFilter | None) -> CapabilityFilter:
    return lambda capability: isinstance(capability, Tool) and (where is None or where(capability))


class MCPRuntime:
    """Discovers, retrieves, and invokes the capabilities of MCP servers.

    A runtime owns everything it creates — the servers and their connections, the
    default registry, retrieval caches, circuit breakers, schedulers, and
    background tasks — and shares none of it with other runtimes. Create one
    runtime per tenant, agent, or trust boundary, and close it with `close` or
    `async with`.

    Registering a server stores a factory, not a connection. Discovery lists
    capability metadata into the registry; retrieval ranks that metadata without
    calling any server; a server is connected only when an operation needs it.
    Every operation on a server runs through one resilience pipeline: concurrency
    limits, interceptors, a circuit breaker per server and operation, retries,
    rate limiting, and a timeout per attempt.

    Example:
        ```python
        async with MCPRuntime() as runtime:
            await runtime.register(
                RegisterServerRequest(server_id="docs", target="https://example.com/mcp")
            )
            await runtime.refresh()
            [tool] = await runtime.retrieve(RetrieveRequest(query="search the docs", limit=1))
            result = await runtime.execute(
                ExecuteRequest(capability_id=tool.capability_id, arguments={"query": "routing"})
            )
        ```
    """

    def __init__(self, config: RuntimeConfig | None = None) -> None:
        """Create a runtime from `config`; `RuntimeConfig()` when `None`."""
        config = config if config is not None else RuntimeConfig()
        self._config = config
        self._registry: CapabilityRegistry = (
            config.registry if config.registry is not None else InMemoryRegistry()
        )
        self._retriever: CapabilityRetriever = (
            config.retriever if config.retriever is not None else LoomRetriever()
        )
        self._pipeline = OperationPipeline(config)
        self._stores: dict[int, str] = {}
        self._servers: dict[str, _Server] = {}
        self._closed = False
        # The handles that `close` shut down, which a cancelled close leaves closing.
        self._shut_down: list[ServerHandle] = []

    async def __aenter__(self) -> Self:
        """Return the runtime."""
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        """Close the runtime."""
        await self.close()

    @property
    def config(self) -> RuntimeConfig:
        """The configuration of the runtime."""
        return self._config

    @property
    def registry(self) -> CapabilityRegistry:
        """The registry that stores capability metadata."""
        return self._registry

    @property
    def retriever(self) -> CapabilityRetriever:
        """The retriever that ranks capabilities."""
        return self._retriever

    @property
    def resilience(self) -> ResiliencePolicy:
        """The resilience policy of servers registered without their own."""
        return self._config.resilience

    @property
    def servers(self) -> tuple[str, ...]:
        """The IDs of the registered servers, in registration order."""
        return tuple(name for name, server in self._servers.items() if server.active)

    @property
    def closed(self) -> bool:
        """Whether the runtime is closed."""
        return self._closed

    async def register(self, request: RegisterServerRequest) -> None:
        """Register a server without connecting to it.

        Raises:
            ConfigurationError: If the ID is taken by a registered server or one
                that is still being unregistered, or the state store is used by
                another registered server.
            RefreshError: If `refresh.on_register` is set and the refresh fails;
                the server is not registered then.
            ServerNotFoundError: If the server was unregistered before its
                registration completed.
            RuntimeClosedError: If the runtime is closed, including while the
                registration was in progress.
        """
        self._ensure_open()
        server_id = request.server_id
        policy = request.refresh
        target = request.target
        factory: AdapterFactory = (
            functools.partial(
                FastMCPAdapter,
                FastMCPConfig(target=target, client_options=request.client_options),
            )
            if target is not None
            # The request holds exactly one of a target and an adapter factory.
            else cast("AdapterFactory", request.adapter_factory)
        )
        self._ensure_available(server_id)
        store = await self._state_store(server_id, policy)
        self._ensure_open()
        self._ensure_available(server_id)
        if store is not None and id(store) in self._stores:
            msg = (
                f"the state store of server {server_id!r} is used by server "
                f"{self._stores[id(store)]!r}; give each server its own store"
            )
            raise ConfigurationError(msg)
        handle = ServerHandle(server_id, factory)
        source = CapabilitySource(
            functools.partial(self._discover, handle),
            functools.partial(self._reconcile, server_id, restore=store is not None),
        )
        stack = contextlib.AsyncExitStack()
        try:
            engine = RefreshEngine(
                RefreshEngineConfig(
                    source=source,
                    operation=RegistryOperation(self.registry, self._forget),
                    **_present(
                        fingerprint=policy.fingerprint,
                        store=store,
                        config=policy.config,
                        events=self._event_publisher(server_id, policy, stack),
                    ),
                )
            )
        except BaseException:
            await stack.aclose()
            raise
        server = _Server(handle, policy, source, engine, stack)
        self._servers[server_id] = server
        if store is not None:
            self._stores[id(store)] = server_id
            stack.callback(self._stores.pop, id(store), None)
        self._pipeline.add_server(server_id, request.resilience)
        async with server.lock:
            try:
                server.stack.push_async_callback(handle.close)
                await server.stack.enter_async_context(engine)
                if policy.on_register:
                    await self._refresh(server, RefreshRequest(mode=policy.mode))
                    self._ensure_registering(server_id, server)
                if policy.interval is not None:
                    scheduler = AsyncScheduler(
                        functools.partial(
                            self._background_refresh,
                            server_id,
                            TriggerSource.SCHEDULED,
                        ),
                        policy.interval,
                    )
                    await server.stack.enter_async_context(scheduler)
                if policy.change_events is not None:
                    task = asyncio.create_task(
                        self._watch(server_id, policy.change_events),
                        name=f"mcp-capability-router:{server_id}:change-events",
                    )
                    server.stack.push_async_callback(_cancel, task)
                if policy.on_server_change:
                    changes: asyncio.Queue[None] = asyncio.Queue()
                    for task in (
                        asyncio.create_task(
                            self._watch(server_id, changes),
                            name=f"mcp-capability-router:{server_id}:server-change-refreshes",
                        ),
                        asyncio.create_task(
                            self._listen(handle, changes),
                            name=f"mcp-capability-router:{server_id}:server-changes",
                        ),
                    ):
                        server.stack.push_async_callback(_cancel, task)
                self._ensure_registering(server_id, server)
            except BaseException:
                server.active = False
                try:
                    await self._dispose_locked(server_id, server, forget=True)
                except Exception as error:
                    logger.error(
                        "Cleaning up the failed registration of server %r failed: %s",
                        server_id,
                        redact_secrets(str(error)),
                    )
                raise

    async def unregister(self, request: ServerRequest) -> None:
        """Stop a server's automatic refreshes, close it, and forget its capabilities.

        A registration of the server that is still in progress is undone.
        Operations already running on the server finish before its adapter
        closes; new ones are refused. The ID
        can be registered again once this method returns. In a registry shared by
        several processes, the capabilities are removed for every process.

        Raises:
            ServerNotFoundError: If no server is registered under the ID.
            RuntimeClosedError: If the runtime is closed.
        """
        server = self._server(request.server_id)
        server.active = False
        await self._dispose(request.server_id, server, forget=True)

    async def connect(self, request: ServerRequest) -> None:
        """Connect to a server now instead of on first use.

        Raises:
            ServerNotFoundError: If no server is registered under the ID.
            RuntimeClosedError: If the runtime is closed.
        """
        handle = self._server(request.server_id).handle
        await self._pipeline.run(
            OperationContext(server_id=request.server_id, operation=Operation.CONNECT),
            handle.connect,
        )

    async def reconnect(self, request: ServerRequest) -> None:
        """Close the connection to a server and open a new one.

        Raises:
            ServerNotFoundError: If no server is registered under the ID.
            RuntimeClosedError: If the runtime is closed.
        """
        handle = self._server(request.server_id).handle
        await self._pipeline.run(
            OperationContext(server_id=request.server_id, operation=Operation.CONNECT),
            handle.reconnect,
        )

    async def refresh(
        self, request: RefreshServersRequest | None = None
    ) -> dict[str, RefreshResult]:
        """Refresh servers concurrently; every registered server when `request` is `None`.

        Every refresh runs to completion, even when others fail. Capabilities
        that failed to store are reported in a result's `errors` with status
        `PARTIAL`, without raising.

        Returns:
            The result of each server, by server ID.

        Raises:
            ExceptionGroup: With one `RefreshError` per server whose refresh
                failed as a whole, for example because discovery failed, after
                all refreshes completed.
            ServerNotFoundError: If a server in `server_ids`, or the server of a
                capability in `resource_ids`, is not registered.
            RuntimeClosedError: If the runtime is closed.
        """
        request = request if request is not None else RefreshServersRequest()
        self._ensure_open()
        if request.resource_ids:
            names = sorted({capability_server_id(key) for key in request.resource_ids})
            servers = {name: self._server(name) for name in names}
        elif request.server_ids is not None:
            servers = {name: self._server(name) for name in dict.fromkeys(request.server_ids)}
        else:
            servers = {name: server for name, server in self._servers.items() if server.active}
        refreshes = {
            name: RefreshRequest(
                mode=request.refresh_mode,
                resource_ids=frozenset(
                    key for key in request.resource_ids if capability_server_id(key) == name
                ),
                selector=request.selector,
                trigger=TriggerSource.MANUAL,
                metadata=request.metadata,
                correlation_id=request.correlation_id,
            )
            for name in servers
        }
        outcomes = await asyncio.gather(
            *(self._refresh(server, refreshes[name]) for name, server in servers.items()),
            return_exceptions=True,
        )
        results: dict[str, RefreshResult] = {}
        errors: list[Exception] = []
        for server_id, outcome in zip(servers, outcomes, strict=True):
            if isinstance(outcome, RefreshResult):
                results[server_id] = outcome
            elif isinstance(outcome, Exception):
                errors.append(outcome)
            else:
                raise outcome
        if errors:
            msg = f"refresh failed for {len(errors)} of {len(servers)} servers"
            raise ExceptionGroup(msg, errors)
        return results

    async def retrieve(self, request: RetrieveRequest) -> list[Capability]:
        """Rank the known capabilities against a query, without calling any server.

        When nothing matches, servers are refreshed and retrieval runs again; see
        `RetrieveRequest`.

        Returns:
            The best matches, best first.

        Raises:
            ServerNotFoundError: If `server_id` or a server in `refresh_servers`
                is not registered.
            RuntimeClosedError: If the runtime is closed.
        """
        hinted = {name: self._server(name) for name in request.refresh_servers}
        matches = await self._rank(request)
        if matches:
            return matches
        targets = hinted | {
            name: server
            for name, server in self._servers.items()
            if server.active and server.policy.on_query_miss
        }
        if request.server_id is not None:
            targets = {name: s for name, s in targets.items() if name == request.server_id}
        if not targets:
            return []
        await asyncio.gather(
            *(self._background_refresh(name, TriggerSource.QUERY) for name in targets)
        )
        return await self._rank(request)

    async def resolve(self, request: CapabilityRequest) -> Capability:
        """Return a capability by its ID.

        Raises:
            CapabilityNotFoundError: If the registry does not hold it.
            RuntimeClosedError: If the runtime is closed.
        """
        return await self._resolve(request.capability_id)

    async def execute(self, request: ExecuteRequest) -> Any:
        """Call a tool.

        Returns:
            Whatever the adapter returns; FastMCP's `CallToolResult` for
            `FastMCPAdapter`.

        Raises:
            CapabilityNotFoundError: If the tool is unknown.
            CapabilityTypeError: If the capability is not a tool.
            CircuitOpenError: If the circuit of the server is open.
            ServerError: If the server operation fails.
            RuntimeClosedError: If the runtime is closed.
        """
        tool = await self._typed(request.capability_id, Tool)
        values = dict(request.arguments)
        return await self._operate(
            tool,
            Operation.CALL_TOOL,
            values,
            lambda adapter: adapter.call_tool(AdapterToolRequest(name=tool.name, arguments=values)),
        )

    async def read_resource(self, request: CapabilityRequest) -> Any:
        """Read a resource.

        Returns:
            Whatever the adapter returns; the MCP resource contents for
            `FastMCPAdapter`.

        Raises:
            CapabilityNotFoundError: If the resource is unknown.
            CapabilityTypeError: If the capability is not a resource.
            CircuitOpenError: If the circuit of the server is open.
            ServerError: If the server operation fails.
            RuntimeClosedError: If the runtime is closed.
        """
        resource = await self._typed(request.capability_id, Resource)
        return await self._operate(
            resource,
            Operation.READ_RESOURCE,
            None,
            lambda adapter: adapter.read_resource(resource.uri),
        )

    async def read_resource_template(self, request: ResourceTemplateRequest) -> Any:
        """Read the resource that a resource template names for the given values.

        Returns:
            Whatever the adapter returns; the MCP resource contents for
            `FastMCPAdapter`.

        Raises:
            CapabilityNotFoundError: If the resource template is unknown.
            CapabilityTypeError: If the capability is not a resource template.
            InvalidRequestError: If the URI template is malformed, or the
                arguments lack a required variable or name an unknown one.
            CircuitOpenError: If the circuit of the server is open.
            ServerError: If the server operation fails.
            RuntimeClosedError: If the runtime is closed.
        """
        template = await self._typed(request.capability_id, ResourceTemplate)
        values = dict(request.arguments)
        uri = expand_template(template, values)
        return await self._operate(
            template,
            Operation.READ_RESOURCE,
            values,
            lambda adapter: adapter.read_resource(uri),
        )

    async def get_prompt(self, request: PromptRequest) -> Any:
        """Render a prompt.

        Returns:
            Whatever the adapter returns; the MCP `GetPromptResult` for
            `FastMCPAdapter`.

        Raises:
            CapabilityNotFoundError: If the prompt is unknown.
            CapabilityTypeError: If the capability is not a prompt.
            InvalidRequestError: If a required argument is missing.
            CircuitOpenError: If the circuit of the server is open.
            ServerError: If the server operation fails.
            RuntimeClosedError: If the runtime is closed.
        """
        prompt = await self._typed(request.capability_id, Prompt)
        values = dict(request.arguments)
        missing = [
            argument.name
            for argument in prompt.arguments
            if argument.required and argument.name not in values
        ]
        if missing:
            msg = f"prompt {prompt.name!r} requires the arguments {missing}"
            raise InvalidRequestError(msg)
        return await self._operate(
            prompt,
            Operation.GET_PROMPT,
            values,
            lambda adapter: adapter.get_prompt(
                AdapterPromptRequest(name=prompt.name, arguments=values)
            ),
        )

    async def tool(self, request: ToolRequest) -> RoutedTool:
        """Return a routed tool that calls a tool.

        Raises:
            CapabilityNotFoundError: If the tool is unknown.
            CapabilityTypeError: If the capability is not a tool.
            RuntimeClosedError: If the runtime is closed.
        """
        capability = await self._typed(request.capability_id, Tool)
        return RoutedTool(
            RoutedToolConfig(
                name=request.name or capability.name, capability=capability, runtime=self
            )
        )

    async def route_tools(self, request: RouteToolsRequest) -> list[RoutedTool]:
        """Return the tools that best match a query, ready to show to a model.

        Tools are found with `retrieve`, so servers whose policy sets
        `on_query_miss` are refreshed when nothing matches. `resolve_tool` maps
        the routed names back.

        Returns:
            The best matches, best first.

        Raises:
            ServerNotFoundError: If `server_id` is not registered.
            RuntimeClosedError: If the runtime is closed.
        """
        capabilities = await self.retrieve(
            RetrieveRequest(
                query=request.query,
                type=CapabilityType.TOOL,
                server_id=request.server_id,
                limit=request.limit,
                where=_tool_filter(request.where),
                include_unhealthy=request.include_unhealthy,
            )
        )
        return [
            RoutedTool(
                RoutedToolConfig(
                    name=self._routed_name(tool, request.server_id), capability=tool, runtime=self
                )
            )
            for tool in capabilities
            if isinstance(tool, Tool)
        ]

    async def resolve_tool(self, request: ResolveToolRequest) -> RoutedTool | None:
        """Return the routed tool that a model called by name.

        Use it when a model calls a tool that was routed on an earlier turn.

        Returns:
            The routed tool, or `None` if no known tool has that name.

        Raises:
            InvalidRequestError: If the name matches tools of several servers.
            ServerNotFoundError: If `server_id` is not registered.
            RuntimeClosedError: If the runtime is closed.
        """
        allows = _tool_filter(request.where)
        name = request.name
        if request.server_id is not None:
            self._server(request.server_id)
            candidates = [(request.server_id, name)]
        else:
            self._ensure_open()
            candidates = split_qualified_tool_name(name, self.servers)
        ids = [
            make_id(candidate, CapabilityType.TOOL, tool_name)
            for candidate, tool_name in candidates
        ]
        found = await self.registry.get_many(ids)
        matches = [tool for key in ids if isinstance(tool := found.get(key), Tool) and allows(tool)]
        if len(matches) > 1:
            servers = ", ".join(sorted(match.server_id for match in matches))
            msg = f"tool name {name!r} is ambiguous between servers: {servers}"
            raise InvalidRequestError(msg)
        return (
            RoutedTool(RoutedToolConfig(name=name, capability=matches[0], runtime=self))
            if matches
            else None
        )

    def as_mcp_server(self, config: GatewayConfig | None = None) -> FastMCP:
        """Return a FastMCP server that serves the router to any MCP client.

        The server offers the tools, resources, and prompts of every registered
        server, and calls them through the runtime, so the resilience pipeline,
        interceptors, metrics, and health tracking apply. Tools and prompts are
        named `{server_id}_{name}`. Run it with any FastMCP transport, for
        example `await server.run_async(transport="http")`, or connect to it
        in-process with `fastmcp.Client(server)`. Keep the runtime open while
        the server runs.

        Args:
            config: The name, mode, and options of the server; `GatewayConfig()`,
                search mode, when `None`.

        Raises:
            ConfigurationError: If code mode is requested without the `codemode`
                extra.
            RuntimeClosedError: If the runtime is closed.
        """
        from .gateway import GatewayConfig, _build_server

        self._ensure_open()
        return _build_server(self, config if config is not None else GatewayConfig())

    async def health(self, request: ServerRequest) -> HealthState:
        """Return the health of a server, the worst among its circuits.

        Raises:
            ServerNotFoundError: If no server is registered under the ID.
            RuntimeClosedError: If the runtime is closed.
        """
        self._server(request.server_id)
        return await self._pipeline.health(request.server_id)

    @staticmethod
    def _routed_name(tool: Tool, server_id: str | None) -> str:
        if server_id is not None:
            return tool.name
        return qualified_tool_name(tool.server_id, tool.name)

    async def _rank(self, request: RetrieveRequest) -> list[Capability]:
        self._ensure_open()
        if request.server_id is not None:
            self._server(request.server_id)
        candidates = await self.registry.list(
            RegistryListRequest(server_id=request.server_id, type=request.type)
        )
        if request.where is not None:
            candidates = [capability for capability in candidates if request.where(capability)]
        if not request.include_unhealthy and candidates:
            unhealthy = await self._unhealthy({c.server_id for c in candidates})
            if unhealthy:
                candidates = [c for c in candidates if c.server_id not in unhealthy]
        if not candidates:
            return []
        # The registry and the health checks may have yielded to `close`; a query
        # that starts on the retriever after it closed would start a new engine.
        self._ensure_open()
        return await self.retriever.retrieve(
            CandidateRetrievalRequest(
                query=request.query, candidates=candidates, limit=request.limit
            )
        )

    async def _resolve(self, capability_id: str) -> Capability:
        self._ensure_open()
        capability = await self.registry.get(capability_id)
        if capability is None:
            msg = f"no capability {capability_id!r}; refresh its server first"
            raise CapabilityNotFoundError(msg)
        return capability

    async def close(self) -> None:
        """Stop refreshing, then close every server, the registry, and the retriever.

        New operations are refused at once. Operations already running finish on
        their adapters, which close afterwards, and retrievals already running
        finish before the retriever closes. Running refreshes and
        registrations in progress are awaited; the registrations are undone.
        Capabilities stay in external registries. Bound the wait with
        `async with asyncio.timeout(10): await runtime.close()`: when the
        timeout cancels `close`, the adapters still in use start closing
        immediately, without being waited for, and the registry, the retriever,
        and the circuit breakers are still released. Calling `close` again waits
        for the adapters still closing; no adapter is closed twice.

        Raises:
            ExceptionGroup: If closing some servers, the registry, or the retriever
                failed; every other resource is still closed.
        """
        if self._closed:
            await self._settle(self._shut_down)
            return
        self._closed = True
        servers = list(self._servers.items())
        self._shut_down = [server.handle for _, server in servers]
        for _, server in servers:
            server.active = False
        errors: list[BaseException] = []
        try:
            outcomes = await asyncio.gather(
                *(self._dispose(name, server, forget=False) for name, server in servers),
                return_exceptions=True,
            )
            errors.extend(outcome for outcome in outcomes if isinstance(outcome, BaseException))
        finally:
            try:
                for resource in (self.registry, self.retriever):
                    try:
                        await resource.close()
                    except Exception as error:
                        errors.append(error)
            finally:
                await self._pipeline.aclose()
        if errors:
            msg = "errors while closing the runtime"
            raise BaseExceptionGroup(msg, errors)

    @staticmethod
    async def _settle(handles: list[ServerHandle]) -> None:
        outcomes = await asyncio.gather(
            *(handle.close() for handle in handles), return_exceptions=True
        )
        if errors := [outcome for outcome in outcomes if isinstance(outcome, BaseException)]:
            msg = "errors while closing the runtime"
            raise BaseExceptionGroup(msg, errors)

    def _ensure_open(self) -> None:
        if self._closed:
            msg = "the runtime is closed"
            raise RuntimeClosedError(msg)

    def _server(self, server_id: str) -> _Server:
        self._ensure_open()
        server = self._servers.get(server_id)
        if server is None or not server.active:
            msg = f"no server {server_id!r} is registered"
            raise ServerNotFoundError(msg)
        return server

    async def _unhealthy(self, server_ids: set[str]) -> set[str]:
        ordered = sorted(server_ids)
        states = await asyncio.gather(*(self._pipeline.health(server_id) for server_id in ordered))
        return {
            server_id
            for server_id, state in zip(ordered, states, strict=True)
            if state is HealthState.UNHEALTHY
        }

    def _ensure_registering(self, server_id: str, server: _Server) -> None:
        """Raise if the registration of `server` was undone while in progress."""
        if server.active:
            return
        self._ensure_open()
        msg = f"server {server_id!r} was unregistered while it was being registered"
        raise ServerNotFoundError(msg)

    async def _typed[C: Capability](self, capability_id: str, kind: type[C]) -> C:
        capability = await self._resolve(capability_id)
        if not isinstance(capability, kind):
            msg = f"{capability_id!r} is a {capability.type}, not a {kind.__name__.lower()}"
            raise CapabilityTypeError(msg)
        return capability

    async def _operate[T](
        self,
        capability: Capability,
        operation: Operation,
        arguments: Mapping[str, Any] | None,
        use: Callable[[MCPAdapter], Awaitable[T]],
    ) -> T:
        handle = self._server(capability.server_id).handle
        context = OperationContext(
            server_id=capability.server_id,
            operation=operation,
            capability=capability,
            arguments=arguments,
        )
        return await self._pipeline.run(context, lambda: self._use(handle, use))

    async def _use[T](self, handle: ServerHandle, use: Callable[[MCPAdapter], Awaitable[T]]) -> T:
        broken: MCPAdapter | None = None
        try:
            async with handle.lease() as adapter:
                try:
                    return await use(adapter)
                except (ServerConnectionError, ConnectionError):
                    broken = adapter
                    raise
        finally:
            # Retired after the lease is released, so it closes once the other
            # operations on it finish.
            if broken is not None:
                await handle.discard(broken)

    async def _discover(self, handle: ServerHandle) -> Sequence[Capability]:
        server_id = handle.server_id
        return await self._pipeline.run(
            OperationContext(server_id=server_id, operation=Operation.DISCOVER),
            lambda: self._use(handle, lambda adapter: discover_capabilities(adapter, server_id)),
        )

    async def _refresh(self, server: _Server, request: RefreshRequest) -> RefreshResult:
        server_id = server.handle.server_id
        try:
            result = await server.engine.refresh(request)
        except refresh_engine.ConfigurationError as error:
            raise ConfigurationError(str(error)) from error
        except refresh_engine.EngineClosedError as error:
            self._ensure_open()
            msg = f"server {server_id!r} was unregistered during the refresh"
            raise ServerNotFoundError(msg) from error
        if result.status is RefreshStatus.FAILED:
            cause = server.source.take_error()
            detail = "; ".join(issue.message for issue in result.errors)
            msg = f"refresh of server {server_id!r} failed: {detail or 'no detail'}"
            raise RefreshError(RefreshFailure(message=msg, result=result)) from cause
        return result

    async def _background_refresh(self, server_id: str, trigger: TriggerSource) -> None:
        server = self._servers.get(server_id)
        if server is None or not server.active:
            return
        try:
            await self._refresh(server, RefreshRequest(mode=server.policy.mode, trigger=trigger))
        except (RefreshError, ServerNotFoundError, RuntimeClosedError) as error:
            logger.warning(
                "Automatic %s refresh of server %r failed: %s",
                trigger,
                server_id,
                redact_secrets(str(error)),
            )
        except Exception as error:
            logger.error(
                "Automatic %s refresh of server %r failed: %s",
                trigger,
                server_id,
                redact_secrets(str(error)),
            )

    async def _watch(self, server_id: str, events: RefreshEventSource) -> None:
        # A burst of events that arrives during a refresh causes one more refresh.
        try:
            if isinstance(events, asyncio.Queue):
                while True:
                    await events.get()
                    received = 1
                    while not events.empty():
                        events.get_nowait()
                        received += 1
                    try:
                        await self._background_refresh(server_id, TriggerSource.EVENT)
                    finally:
                        for _ in range(received):
                            events.task_done()
            else:
                await self._watch_iterable(server_id, events)
        except Exception as error:
            logger.error(
                "The change events of server %r failed: %s",
                server_id,
                redact_secrets(str(error)),
            )

    async def _watch_iterable(self, server_id: str, events: AsyncIterable[object]) -> None:
        changed = asyncio.Event()
        wake = asyncio.Event()

        async def read() -> None:
            async for _ in events:
                changed.set()
                wake.set()

        reader = asyncio.create_task(read())
        reader.add_done_callback(lambda _: wake.set())
        try:
            while True:
                if changed.is_set():
                    changed.clear()
                    await self._background_refresh(server_id, TriggerSource.EVENT)
                elif reader.done():
                    break
                else:
                    wake.clear()
                    await wake.wait()
            await reader
        finally:
            if not reader.done():
                reader.cancel()
                await asyncio.gather(reader, return_exceptions=True)

    async def _listen(self, handle: ServerHandle, changes: asyncio.Queue[None]) -> None:
        """Listen to each adapter of the server in turn, until the server closes.

        Transient failures (`is_retryable`) are retried after a delay that
        doubles from `_LISTEN_RETRY_DELAY` up to `_LISTEN_RETRY_MAX_DELAY`, and
        restarts at the first once the server announces again; a lost
        connection is replaced first. After a permanent failure to connect, the
        listener waits until an operation connects the server.
        """
        server_id = handle.server_id
        delay = _LISTEN_RETRY_DELAY

        def heard() -> None:
            nonlocal delay
            delay = _LISTEN_RETRY_DELAY

        resumed = False
        while True:
            broken: MCPAdapter | None = None
            try:
                async with handle.observe() as (adapter, retired):
                    if resumed:
                        # Announcements are not replayed, so catch up on any missed.
                        changes.put_nowait(None)
                    resumed = True
                    try:
                        await _relay_changes(server_id, adapter, retired, changes, heard)
                    except (ServerConnectionError, ConnectionError):
                        broken = adapter
                        raise
            except ServerNotFoundError:
                return
            except Exception as error:
                if broken is not None:
                    await handle.discard(broken)
                if not is_retryable(error):
                    logger.warning(
                        "Listening to the changes of server %r failed; listening again "
                        "once it connects: %s",
                        server_id,
                        error,
                    )
                    try:
                        await handle.connected()
                    except ServerNotFoundError:
                        return
                    continue
                logger.warning(
                    "Listening to the changes of server %r failed, retrying in %.0f s: %s",
                    server_id,
                    delay,
                    error,
                )
                await asyncio.sleep(delay)
                delay = min(delay * 2, _LISTEN_RETRY_MAX_DELAY)

    def _ensure_available(self, server_id: str) -> None:
        existing = self._servers.get(server_id)
        if existing is not None:
            state = "registered" if existing.active else "being unregistered"
            msg = f"server {server_id!r} is already {state}"
            raise ConfigurationError(msg)

    async def _state_store(self, server_id: str, policy: RefreshPolicy) -> StateStore | None:
        if policy.state_store is not None:
            return policy.state_store
        factory = self._config.state_store_factory
        if factory is None:
            return None
        store = factory(server_id)
        if inspect.isawaitable(store):
            store = await store
        if not isinstance(store, StateStore):
            msg = (
                f"state_store_factory returned {store!r} for server {server_id!r}, "
                "which does not subclass refresh_engine.StateStore"
            )
            raise ConfigurationError(msg)
        return store

    def _event_publisher(
        self, server_id: str, policy: RefreshPolicy, stack: contextlib.AsyncExitStack
    ) -> EventPublisher | None:
        handlers: list[EventHandlerLike] = list(policy.event_handlers)
        if self._config.metrics is not None:
            handlers.append(MetricsEventHandler(ServerScopedSink(self._config.metrics, server_id)))
        if policy.events is None and not handlers:
            return None
        publisher = policy.events if policy.events is not None else AsyncEventPublisher()
        for handler in handlers:
            publisher.subscribe(handler)
            stack.callback(_unsubscribe, publisher, handler)
        return publisher

    async def _reconcile(
        self, server_id: str, discovered: Sequence[Capability], *, restore: bool
    ) -> None:
        """Align the registry with the first discovery of a registration.

        A new registration cannot know which capabilities an earlier one, such as
        a previous process with a durable registry, stored and the server has
        since removed, so they are removed here. With a state store, refresh-engine
        skips the capabilities whose fingerprints it already holds, so the ones
        that the registry lacks, for example after a restart with an in-memory
        registry, are stored here.
        """
        ids = {capability.capability_id for capability in discovered}
        stored = await self.registry.list(RegistryListRequest(server_id=server_id))
        dropped = [c.capability_id for c in stored if c.capability_id not in ids]
        for capability_id in dropped:
            await self.registry.remove(capability_id)
        if dropped:
            await self._forget(dropped)
        if restore:
            known = {capability.capability_id for capability in stored}
            missing = [c for c in discovered if c.capability_id not in known]
            if missing:
                await self.registry.upsert_many(missing)

    async def _dispose(self, server_id: str, server: _Server, *, forget: bool) -> None:
        async with server.lock:
            await self._dispose_locked(server_id, server, forget=forget)

    async def _dispose_locked(self, server_id: str, server: _Server, *, forget: bool) -> None:
        if server.disposed:
            return
        server.disposed = True
        try:
            await server.stack.aclose()
        finally:
            self._pipeline.remove_server(server_id)
            try:
                if forget:
                    stored = await self.registry.list(RegistryListRequest(server_id=server_id))
                    await self.registry.remove_server(server_id)
                    await self._forget([c.capability_id for c in stored])
            finally:
                # The entry reserved the ID until now; it cannot have been replaced.
                del self._servers[server_id]

    async def _forget(self, capability_ids: Collection[str]) -> None:
        # Candidates come from the registry, so a stale index entry is never
        # returned; a failure only delays reclaiming its space.
        if not capability_ids:
            return
        try:
            await self.retriever.forget(capability_ids)
        except Exception as error:
            logger.warning(
                "The retriever failed to forget %d removed capabilities: %s",
                len(capability_ids),
                redact_secrets(str(error)),
            )
