"""The MCP adapter for servers that FastMCP can reach."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Self, cast

from fastmcp import Client, FastMCP
from fastmcp.client.transports import ClientTransport
from pydantic import Field, model_validator

from ._internal.model import FrozenModel
from ._internal.translation import translate_error, translated
from .contracts import AdapterPromptRequest, AdapterToolRequest, MCPAdapter
from .errors import InvalidRequestError, ToolExecutionError
from .models import CapabilityType

if TYPE_CHECKING:
    from fastmcp.client.client import CallToolResult
    from fastmcp.client.messages import MessageHandlerT
    from mcp import types

type FastMCPTarget = Client[Any] | ClientTransport | FastMCP | str | Path | Mapping[str, Any]
"""Anything that `fastmcp.Client` accepts: a URL, a script path, an MCP
configuration dictionary, an in-process `FastMCP` server, a transport, or a
client."""


class FastMCPConfig(FrozenModel):
    """What `FastMCPAdapter` connects to, and how.

    Raises:
        pydantic.ValidationError: If a value is invalid, or `client_options` are
            given with a prebuilt `fastmcp.Client`, which is configured already.
    """

    target: FastMCPTarget = Field(repr=False)
    """A `fastmcp.Client`, or anything a `fastmcp.Client` accepts. Left out of the
    `repr`, since it may hold credentials."""

    client_options: Mapping[str, Any] = Field(default={}, repr=False)
    """Keyword arguments of the `fastmcp.Client` created for `target`, such as
    `auth`, `timeout`, `init_timeout`, `client_info`, `roots`, or the sampling,
    elicitation, logging, progress, and message handlers. Left out of the `repr`,
    since it may hold credentials."""

    @model_validator(mode="after")
    def _options_need_a_target(self) -> Self:
        if self.client_options and isinstance(self.target, Client):
            msg = (
                "client options cannot be applied to a prebuilt fastmcp.Client; "
                "configure the client instead"
            )
            raise ValueError(msg)
        return self


class FastMCPAdapter(MCPAdapter):
    """Connects the runtime to an MCP server through a FastMCP client.

    Works with every server and transport that FastMCP supports: Streamable HTTP
    URLs, Python or Node scripts over stdio, MCP configuration dictionaries,
    in-process `FastMCP` servers, and prebuilt `fastmcp.Client` instances with
    their own authentication, headers, and handlers.

    The client session is opened by `connect` and held until `close`, so every
    operation reuses one connection. Discovery returns metadata only; resources
    are not read until `read_resource` is called.

    Results:

    - `call_tool` returns FastMCP's `CallToolResult`: the MCP content blocks,
      the structured content, the result metadata, and `data`, the structured
      content parsed against the tool's output schema. A tool that reports an
      error raises `ToolExecutionError`.
    - `read_resource` returns the MCP resource contents: a list of
      `mcp.types.TextResourceContents` and `mcp.types.BlobResourceContents`.
    - `get_prompt` returns the MCP `mcp.types.GetPromptResult`.

    FastMCP, MCP, and transport errors are translated into the router's
    `ServerError` subclasses, so the resilience pipeline classifies them.

    `changes` reports the server's list-changed notifications: through a
    `subscriptions/listen` stream on MCP 2026-07-28 connections, and through the
    client's message handler on earlier ones, where the application's own
    `message_handler` still receives every message. A prebuilt `fastmcp.Client`
    keeps its message handler, so on earlier connections it reports no changes.
    """

    def __init__(self, config: FastMCPConfig) -> None:
        """Create an adapter that connects as `config` describes."""
        target = config.target
        self._relay: _ChangeRelay | None = None
        if isinstance(target, Client):
            self._client: Client[Any] = target
        else:
            options = dict(config.client_options)
            self._relay = _ChangeRelay(options.get("message_handler"))
            options["message_handler"] = self._relay
            self._client = Client(cast("Any", target), **options)
        self._connected = False
        self._closing: asyncio.Task[None] | None = None

    @property
    def client(self) -> Client[Any]:
        """The FastMCP client that this adapter uses."""
        return self._client

    async def connect(self) -> None:
        """Open the client session; do nothing if it is already open."""
        if self._connected:
            return
        await translated(self._client.__aenter__())
        self._connected = True

    async def close(self) -> None:
        """Close the client session; do nothing if it is not open.

        The session closes in a task that concurrent and later calls share, so a
        cancelled caller does not interrupt it. The adapter is disconnected only
        once the client's exit returns; if the exit fails, every call raises its
        error, and if the task is cancelled from outside, the next call exits again.
        """
        closing = self._closing
        if closing is None or closing.cancelled():
            if not self._connected:
                return
            closing = asyncio.get_running_loop().create_task(
                self._client.__aexit__(None, None, None)
            )
            closing.add_done_callback(self._exited)
            self._closing = closing
        await asyncio.shield(closing)

    def _exited(self, closing: asyncio.Task[None]) -> None:
        if not closing.cancelled() and closing.exception() is None:
            self._connected = False
            self._closing = None

    async def list_tools(self) -> list[types.Tool]:
        """Return the tools of the server, or none if it does not offer tools."""
        return await self._list("tools", self._client.list_tools)

    async def list_resources(self) -> list[types.Resource]:
        """Return the resources of the server, without reading them."""
        return await self._list("resources", self._client.list_resources)

    async def list_resource_templates(self) -> list[types.ResourceTemplate]:
        """Return the resource templates of the server."""
        return await self._list("resources", self._client.list_resource_templates)

    async def list_prompts(self) -> list[types.Prompt]:
        """Return the prompts of the server."""
        return await self._list("prompts", self._client.list_prompts)

    async def changes(self) -> AsyncGenerator[CapabilityType, None]:
        """Yield the kind of capability whose list the server announces as changed.

        Only the lists whose changes the server offers to announce are watched;
        the iteration ends at once if there are none.

        Raises:
            ServerConnectionError: If the stream of announcements is lost.
        """
        from mcp.client.subscriptions import (
            ListenNotSupportedError,
            PromptsListChanged,
            ResourcesListChanged,
            ToolsListChanged,
        )

        kinds: dict[type[object], CapabilityType] = {
            ToolsListChanged: CapabilityType.TOOL,
            ResourcesListChanged: CapabilityType.RESOURCE,
            PromptsListChanged: CapabilityType.PROMPT,
        }
        capabilities = self._client.server_capabilities
        watched = {
            kind: capabilities is None
            or bool(getattr(getattr(capabilities, kind), "list_changed", False))
            for kind in _LISTS
        }
        if not any(watched.values()):
            return
        try:
            async with self._client.listen(
                tools_list_changed=watched["tools"],
                resources_list_changed=watched["resources"],
                prompts_list_changed=watched["prompts"],
            ) as subscription:
                async for event in subscription:
                    kind = kinds.get(type(event))
                    if kind is not None:
                        yield kind
        except ListenNotSupportedError:
            if self._relay is None:
                return
            while True:
                for kind in await self._relay.wait():
                    yield kind
        except Exception as error:
            replacement = translate_error(error)
            if replacement is error:
                raise
            raise replacement  # noqa: B904 - `translate_error` chains it

    async def call_tool(self, request: AdapterToolRequest) -> CallToolResult:
        """Call the tool `name` and return its result.

        Raises:
            ToolExecutionError: If the tool reports an error, including when
                the server has no tool named `name`.
            InvalidRequestError: If the server rejects the request.
        """
        name, arguments = request.name, request.arguments
        result = await translated(
            self._client.call_tool(name, dict(arguments), raise_on_error=False)
        )
        if result.is_error:
            raise ToolExecutionError(_error_text(result) or f"tool {name!r} failed")
        return result

    async def read_resource(
        self, uri: str
    ) -> list[types.TextResourceContents | types.BlobResourceContents]:
        """Read the resource at `uri`."""
        return await translated(self._client.read_resource(uri))

    async def get_prompt(self, request: AdapterPromptRequest) -> types.GetPromptResult:
        """Render the requested prompt."""
        return await translated(self._client.get_prompt(request.name, dict(request.arguments)))

    async def _list[T](
        self,
        kind: Literal["tools", "resources", "prompts"],
        listing: Callable[[], Awaitable[list[T]]],
    ) -> list[T]:
        """List one kind of capability, if the server offers it.

        Servers advertise the kinds they offer when the session starts; many offer
        only tools. Listing a kind that the server does not offer would fail the
        whole discovery, so it is skipped, and a server that answers "method not
        found" despite advertising the kind is treated the same way.
        """
        from mcp import types
        from mcp.shared.exceptions import MCPError

        capabilities = self._client.server_capabilities
        if capabilities is not None and getattr(capabilities, kind) is None:
            return []
        try:
            return await translated(listing())
        except InvalidRequestError as error:
            cause = error.__cause__
            if isinstance(cause, MCPError) and cause.error.code == types.METHOD_NOT_FOUND:
                return []
            raise


_LISTS = ("tools", "resources", "prompts")


class _ChangeRelay:
    """The message handler of a client created by `FastMCPAdapter`.

    Passes every message on to the application's handler, and records the lists
    that the server announces as changed on connections without
    `subscriptions/listen`.
    """

    def __init__(self, handler: MessageHandlerT | None) -> None:
        self._handler = handler
        self._changed: set[CapabilityType] = set()
        self._signal = asyncio.Event()

    async def __call__(self, message: types.ServerNotification | Exception) -> None:
        from mcp import types

        match message:
            case types.ToolListChangedNotification():
                self._announce(CapabilityType.TOOL)
            case types.ResourceListChangedNotification():
                self._announce(CapabilityType.RESOURCE)
            case types.PromptListChangedNotification():
                self._announce(CapabilityType.PROMPT)
            case _:
                pass
        if self._handler is not None:
            await self._handler(message)

    def _announce(self, kind: CapabilityType) -> None:
        # A set, so announcements nobody reads take no more than one entry a kind.
        self._changed.add(kind)
        self._signal.set()

    async def wait(self) -> list[CapabilityType]:
        """Wait for announcements, and return the kinds announced since the last call."""
        await self._signal.wait()
        self._signal.clear()
        changed = sorted(self._changed)
        self._changed.clear()
        return changed


def _error_text(result: CallToolResult) -> str:
    """Join the text blocks of a failed tool result into one message."""
    from mcp import types

    return "\n".join(
        block.text for block in result.content if isinstance(block, types.TextContent)
    ).strip()
