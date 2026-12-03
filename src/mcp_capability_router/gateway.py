"""The MCP gateway: the router served as one MCP server."""

from __future__ import annotations

import base64
import importlib.util
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Annotated, Any, Literal, Self

from fastmcp import FastMCP
from fastmcp.client.client import CallToolResult
from fastmcp.exceptions import PromptError, ResourceError, ToolError
from fastmcp.prompts.base import Message, PromptResult
from fastmcp.prompts.base import Prompt as MCPPrompt
from fastmcp.prompts.base import PromptArgument as MCPPromptArgument
from fastmcp.resources.base import Resource as MCPResource
from fastmcp.resources.base import ResourceContent, ResourceResult
from fastmcp.resources.template import ResourceTemplate as MCPResourceTemplate
from fastmcp.server.context import Context  # noqa: TC002 - FastMCP reads the annotation
from fastmcp.server.providers import Provider
from fastmcp.server.transforms.search.base import BaseSearchTransform
from fastmcp.tools.base import Tool as MCPTool
from fastmcp.tools.base import ToolResult
from mcp import types
from pydantic import Field, PrivateAttr, model_validator

from ._internal.model import FrozenModel, NonEmptyText, PositiveInt
from ._internal.naming import qualified_tool_name
from .contracts import RegistryListRequest
from .errors import ConfigurationError, MCPCapabilityRouterError
from .inputs import (
    CapabilityRequest,
    ExecuteRequest,
    PromptRequest,
    ResolveToolRequest,
    ResourceTemplateRequest,
    RetrieveRequest,
)
from .models import Capability, CapabilityType, Prompt, Resource, ResourceTemplate, Tool
from .runtime import MCPRuntime

if TYPE_CHECKING:
    from fastmcp.utilities.versions import VersionSpec

type GatewayMode = Literal["search", "catalog", "code"]
"""What an MCP client sees of the gateway's tools.

- `"search"`: a `search_tools` tool that ranks the tools with the runtime's
  retriever, and a `call_tool` tool that calls a found tool.
- `"catalog"`: every tool of every registered server.
- `"code"`: experimental code mode: `search` and `get_schema` tools to find tools,
  and an `execute` tool that runs Python which calls them in FastMCP's sandbox
  provider, by default an in-process interpreter rather than an OS-level boundary;
  needs the `codemode` extra.
"""

_META_KEY = "mcp_capability_router"


def _describe(error: BaseException) -> str:
    detail = str(error) or "; ".join(getattr(error, "__notes__", ()))
    return f"{type(error).__name__}: {detail}" if detail else type(error).__name__


def _meta(capability: Capability) -> dict[str, Any]:
    return {
        _META_KEY: {"capability_id": capability.capability_id, "server_id": capability.server_id}
    }


def _capability_id(meta: dict[str, Any] | None) -> str | None:
    value = (meta or {}).get(_META_KEY)
    return value.get("capability_id") if isinstance(value, dict) else None


def _resource_result(result: Any, mime_type: str | None) -> ResourceResult:
    """Convert what an adapter read into FastMCP resource contents."""
    if not isinstance(result, Sequence) or isinstance(result, str | bytes):
        return ResourceResult(contents=[ResourceContent(result, mime_type=mime_type)])
    contents = [
        ResourceContent(
            base64.b64decode(item.blob)
            if isinstance(item, types.BlobResourceContents)
            else getattr(item, "text", item),
            mime_type=getattr(item, "mime_type", None) or mime_type,
        )
        for item in result
    ]
    return ResourceResult(contents=contents)


class _GatewayTool(MCPTool):
    """A tool of a registered server, called through the runtime."""

    _runtime: MCPRuntime = PrivateAttr()

    @classmethod
    def build(cls, runtime: MCPRuntime, tool: Tool) -> _GatewayTool:
        annotations = tool.metadata.get("annotations")
        component = cls(
            name=qualified_tool_name(tool.server_id, tool.name),
            title=tool.title,
            description=tool.description or None,
            parameters=dict(tool.input_schema),
            output_schema=dict(tool.output_schema) if tool.output_schema is not None else None,
            annotations=(
                types.ToolAnnotations.model_validate(dict(annotations))
                if isinstance(annotations, dict)
                else None
            ),
            tags=set(tool.tags),
            meta=_meta(tool),
        )
        component._runtime = runtime
        return component

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        """Call the tool through the runtime."""
        capability_id = _capability_id(self.meta)
        try:
            result = await self._runtime.execute(
                ExecuteRequest(capability_id=str(capability_id), arguments=arguments)
            )
        except (MCPCapabilityRouterError, TimeoutError) as error:
            raise ToolError(_describe(error)) from error
        if isinstance(result, CallToolResult):
            return ToolResult(
                content=result.content,
                structured_content=result.structured_content,
                meta=result.meta,
            )
        return ToolResult(content=result)


class _GatewayResource(MCPResource):
    """A resource of a registered server, read through the runtime."""

    _runtime: MCPRuntime = PrivateAttr()

    @classmethod
    def build(cls, runtime: MCPRuntime, resource: Resource) -> _GatewayResource:
        component = cls(
            uri=resource.uri,
            name=resource.name,
            title=resource.title,
            description=resource.description or None,
            mime_type=resource.mime_type or "text/plain",
            tags=set(resource.tags),
            meta=_meta(resource),
        )
        component._runtime = runtime
        return component

    async def read(self) -> ResourceResult:
        """Read the resource through the runtime."""
        capability_id = _capability_id(self.meta)
        try:
            result = await self._runtime.read_resource(
                CapabilityRequest(capability_id=str(capability_id))
            )
        except (MCPCapabilityRouterError, TimeoutError) as error:
            raise ResourceError(_describe(error)) from error
        return _resource_result(result, self.mime_type)


class _GatewayResourceTemplate(MCPResourceTemplate):
    """A resource template of a registered server, read through the runtime."""

    _runtime: MCPRuntime = PrivateAttr()

    @classmethod
    def build(cls, runtime: MCPRuntime, template: ResourceTemplate) -> _GatewayResourceTemplate:
        from mcp.shared.uri_template import UriTemplate

        names = UriTemplate.parse(template.uri_template).variable_names
        component = cls(
            uri_template=template.uri_template,
            name=template.name,
            title=template.title,
            description=template.description or None,
            mime_type=template.mime_type or "text/plain",
            parameters={
                "type": "object",
                "properties": {name: {"type": "string"} for name in names},
            },
            tags=set(template.tags),
            meta=_meta(template),
        )
        component._runtime = runtime
        return component

    async def _read(self, uri: str, params: dict[str, Any]) -> ResourceResult:  # noqa: ARG002 - FastMCP's signature
        """Read the resource that `params` name through the runtime."""
        capability_id = _capability_id(self.meta)
        values = {
            name: tuple(map(str, value)) if isinstance(value, list | tuple) else str(value)
            for name, value in params.items()
        }
        try:
            result = await self._runtime.read_resource_template(
                ResourceTemplateRequest(capability_id=str(capability_id), arguments=values)
            )
        except (MCPCapabilityRouterError, TimeoutError) as error:
            raise ResourceError(_describe(error)) from error
        return _resource_result(result, self.mime_type)


class _GatewayPrompt(MCPPrompt):
    """A prompt of a registered server, rendered through the runtime."""

    _runtime: MCPRuntime = PrivateAttr()

    @classmethod
    def build(cls, runtime: MCPRuntime, prompt: Prompt) -> _GatewayPrompt:
        component = cls(
            name=qualified_tool_name(prompt.server_id, prompt.name),
            title=prompt.title,
            description=prompt.description or None,
            arguments=[
                MCPPromptArgument(
                    name=argument.name,
                    description=argument.description or None,
                    required=argument.required,
                )
                for argument in prompt.arguments
            ],
            tags=set(prompt.tags),
            meta=_meta(prompt),
        )
        component._runtime = runtime
        return component

    async def render(self, arguments: dict[str, Any] | None = None) -> PromptResult:
        """Render the prompt through the runtime."""
        capability_id = _capability_id(self.meta)
        values = {key: str(value) for key, value in (arguments or {}).items()}
        try:
            result = await self._runtime.get_prompt(
                PromptRequest(capability_id=str(capability_id), arguments=values)
            )
        except (MCPCapabilityRouterError, TimeoutError) as error:
            raise PromptError(_describe(error)) from error
        if isinstance(result, types.GetPromptResult):
            return PromptResult(
                messages=[
                    Message(message.content, role=message.role) for message in result.messages
                ],
                description=result.description,
                meta=result.meta,
            )
        return PromptResult(messages=str(result))


class RouterProvider(Provider):
    """Serves the capabilities of a runtime as FastMCP components.

    Tools and prompts are named `{server_id}_{name}`, as `MCPRuntime.route_tools`
    names tools of several servers, so names never collide. Resources keep their
    URIs, and resource templates their URI templates; when several servers offer
    the same one, the server registered first serves it. Every call runs through
    the runtime, so the resilience pipeline, interceptors, metrics, and health
    tracking apply. The listing follows the
    registry, so refreshed servers show up without restarting the gateway.

    `MCPRuntime.as_mcp_server` builds a server with this provider; add it to a
    `FastMCP` server of your own to mix the router with other components.
    """

    def __init__(self, runtime: MCPRuntime) -> None:
        """Serve the capabilities of `runtime`."""
        super().__init__()
        self._runtime = runtime

    @property
    def runtime(self) -> MCPRuntime:
        """The runtime whose capabilities are served."""
        return self._runtime

    async def _capabilities(self, kind: CapabilityType) -> Sequence[Capability]:
        capabilities = await self._runtime.registry.list(RegistryListRequest(type=kind))
        order = {server_id: index for index, server_id in enumerate(self._runtime.servers)}
        return sorted(
            capabilities,
            key=lambda c: (order.get(c.server_id, len(order)), c.capability_id),
        )

    async def _list_tools(self) -> Sequence[MCPTool]:
        return [
            _GatewayTool.build(self._runtime, tool)
            for tool in await self._capabilities(CapabilityType.TOOL)
            if isinstance(tool, Tool)
        ]

    async def _get_tool(
        self,
        name: str,
        version: VersionSpec | None = None,  # noqa: ARG002 - one version per tool
    ) -> MCPTool | None:
        try:
            tool = await self._runtime.resolve_tool(ResolveToolRequest(name=name))
        except MCPCapabilityRouterError as error:
            raise ToolError(_describe(error)) from error
        return _GatewayTool.build(self._runtime, tool.capability) if tool is not None else None

    async def _list_resources(self) -> Sequence[MCPResource]:
        seen: set[str] = set()
        components: list[MCPResource] = []
        for resource in await self._capabilities(CapabilityType.RESOURCE):
            if isinstance(resource, Resource) and resource.uri not in seen:
                seen.add(resource.uri)
                components.append(_GatewayResource.build(self._runtime, resource))
        return components

    async def _get_resource(
        self,
        uri: str,
        version: VersionSpec | None = None,  # noqa: ARG002 - one version per resource
    ) -> MCPResource | None:
        for component in await self._list_resources():
            if str(component.uri) == uri:
                return component
        return None

    async def _list_resource_templates(self) -> Sequence[MCPResourceTemplate]:
        seen: set[str] = set()
        components: list[MCPResourceTemplate] = []
        for template in await self._capabilities(CapabilityType.RESOURCE_TEMPLATE):
            if isinstance(template, ResourceTemplate) and template.uri_template not in seen:
                seen.add(template.uri_template)
                components.append(_GatewayResourceTemplate.build(self._runtime, template))
        return components

    async def _list_prompts(self) -> Sequence[MCPPrompt]:
        return [
            _GatewayPrompt.build(self._runtime, prompt)
            for prompt in await self._capabilities(CapabilityType.PROMPT)
            if isinstance(prompt, Prompt)
        ]

    async def _get_prompt(
        self,
        name: str,
        version: VersionSpec | None = None,  # noqa: ARG002 - one version per prompt
    ) -> MCPPrompt | None:
        for component in await self._list_prompts():
            if component.name == name:
                return component
        return None


class _Ranker:
    """Ranks gateway tools with the runtime's retriever."""

    def __init__(self, runtime: MCPRuntime, limit: int) -> None:
        self._runtime = runtime
        self._limit = limit

    async def __call__(self, tools: Sequence[MCPTool], query: str) -> Sequence[MCPTool]:
        by_id = {
            capability_id: tool
            for tool in tools
            if (capability_id := _capability_id(tool.meta)) is not None
        }
        if not by_id:
            return []
        matches = await self._runtime.retrieve(
            RetrieveRequest(
                query=query,
                type=CapabilityType.TOOL,
                limit=min(self._limit, len(by_id)),
                where=lambda capability: capability.capability_id in by_id,
            )
        )
        return [by_id[match.capability_id] for match in matches]


class RouterSearchConfig(FrozenModel):
    """How `RouterSearchTransform` ranks tools.

    Raises:
        pydantic.ValidationError: If a value is invalid, or `search_options`
            sets `max_results`.
    """

    runtime: MCPRuntime
    """The runtime whose retriever ranks the tools."""

    max_results: PositiveInt = 5
    """The maximum number of tools per search."""

    search_options: Mapping[str, Any] = {}
    """Options of FastMCP's `BaseSearchTransform`, such as `always_visible`,
    `search_tool_name`, `call_tool_name`, or `search_result_serializer`."""

    @model_validator(mode="after")
    def _own_limit(self) -> Self:
        _reject(self.search_options, "search_options", "max_results")
        return self


class RouterSearchTransform(BaseSearchTransform):
    """Replaces the tool listing with `search_tools` and `call_tool`.

    `search_tools` ranks the tools with the runtime's retriever, so a client
    finds tools by what they do, as `MCPRuntime.route_tools` does. `call_tool`
    calls a found tool; tools also stay callable by name.
    """

    def __init__(self, config: RouterSearchConfig) -> None:
        """Rank tools as `config` describes."""
        super().__init__(max_results=config.max_results, **config.search_options)
        self._config = config
        self._rank = _Ranker(config.runtime, config.max_results)

    @property
    def config(self) -> RouterSearchConfig:
        """The configuration of the transform."""
        return self._config

    def _make_search_tool(self) -> MCPTool:
        transform = self

        async def search_tools(
            query: Annotated[str, "What the tool should do, in natural language"],
            ctx: Context = None,  # type: ignore[assignment]
        ) -> str | list[dict[str, Any]]:
            """Find the tools that best match a description of the task.

            Returns the matching tool definitions, best first, in the format of
            list_tools. Call them with call_tool.
            """
            tools = await transform._get_visible_tools(ctx)
            return await transform._render_results(await transform._search(tools, query))

        return MCPTool.from_function(fn=search_tools, name=self._search_tool_name)

    async def _search(self, tools: Sequence[MCPTool], query: str) -> Sequence[MCPTool]:
        return await self._rank(tools, query)


class GatewayConfig(FrozenModel):
    """The FastMCP server that `MCPRuntime.as_mcp_server` builds.

    Example:
        ```python
        server = runtime.as_mcp_server(
            GatewayConfig(
                mode="search",
                max_results=8,
                search_options={"always_visible": ["docs_search"]},
                server_options={"instructions": "Search for a tool, then call it."},
            )
        )
        ```

    Raises:
        pydantic.ValidationError: If a value is invalid, options are given for
            another mode, or the options set what the configuration sets.
    """

    name: NonEmptyText = "mcp-capability-router"
    """The server name that clients see."""

    mode: GatewayMode = "search"
    """What clients see of the tools; see `GatewayMode`."""

    max_results: PositiveInt = 5
    """The maximum number of tools per search, in search and code mode."""

    search_options: Mapping[str, Any] = {}
    """Search mode: options of FastMCP's `BaseSearchTransform`, such as
    `always_visible`, `search_tool_name`, `call_tool_name`, or
    `search_result_serializer`."""

    code_mode_options: Mapping[str, Any] = Field(default={}, repr=False)
    """Code mode: options of FastMCP's `CodeMode`, such as `sandbox_provider`,
    `execute_tool_name`, `execute_description`, `max_tool_calls`, or
    `wall_clock_timeout_secs`. Left out of the `repr`, since a sandbox provider may
    hold credentials."""

    server_options: Mapping[str, Any] = Field(default={}, repr=False)
    """Options of `fastmcp.FastMCP`, such as `instructions`, `auth`, `middleware`,
    `lifespan`, extra `providers`, or extra `transforms`, which run after the
    gateway's own. Left out of the `repr`, since `auth` holds credentials."""

    @model_validator(mode="after")
    def _options_fit(self) -> Self:
        if self.search_options and self.mode != "search":
            msg = "search_options apply only to search mode"
            raise ValueError(msg)
        if self.code_mode_options and self.mode != "code":
            msg = "code_mode_options apply only to code mode"
            raise ValueError(msg)
        _reject(self.search_options, "search_options", "max_results")
        _reject(self.code_mode_options, "code_mode_options", "discovery_tools")
        _reject(self.server_options, "server_options", "name")
        return self


def _reject(options: Mapping[str, Any], field: str, *keys: str) -> None:
    taken = sorted(set(keys) & set(options))
    if taken:
        msg = f"{field} cannot set {', '.join(taken)}; the configuration sets it"
        raise ValueError(msg)


def _build_server(runtime: MCPRuntime, config: GatewayConfig) -> FastMCP:
    """Build the gateway server; see `MCPRuntime.as_mcp_server`."""
    options = dict(config.server_options)
    transforms = list(options.pop("transforms", None) or ())
    if config.mode == "search":
        transforms.insert(
            0,
            RouterSearchTransform(
                RouterSearchConfig(
                    runtime=runtime,
                    max_results=config.max_results,
                    search_options=config.search_options,
                )
            ),
        )
    elif config.mode == "code":
        if importlib.util.find_spec("pydantic_monty") is None:
            msg = (
                'code mode needs the codemode extra: pip install "mcp-capability-router[codemode]"'
            )
            raise ConfigurationError(msg)
        from fastmcp.experimental.transforms.code_mode import CodeMode, GetSchemas, Search

        transforms.insert(
            0,
            CodeMode(
                discovery_tools=[
                    Search(
                        search_fn=_Ranker(runtime, config.max_results),
                        default_limit=config.max_results,
                    ),
                    GetSchemas(),
                ],
                **config.code_mode_options,
            ),
        )
    providers = [RouterProvider(runtime), *(options.pop("providers", None) or ())]
    return FastMCP(config.name, providers=providers, transforms=transforms, **options)
