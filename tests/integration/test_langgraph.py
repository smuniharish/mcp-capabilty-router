"""Routed MCP tools in a LangGraph graph, run with LangGraph's prebuilt `ToolNode`."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from fastmcp import FastMCP
from fastmcp.utilities.types import Image
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode, tools_condition

from mcp_capability_router import (
    MCPRuntime,
    RefreshPolicy,
    RegisterServerRequest,
    RouteToolsRequest,
    ServerRequest,
)
from mcp_capability_router.integrations.langchain import to_langchain_tool
from tests.support import demo_server

if TYPE_CHECKING:
    from langchain_core.tools import BaseTool


def weather_server() -> FastMCP:
    server = FastMCP("weather")

    @server.tool
    async def forecast(city: str) -> dict[str, Any]:
        """Weather forecast for a city."""
        await asyncio.sleep(0.05)
        return {"city": city, "temp": 21}

    @server.tool
    def radar(city: str) -> Image:
        """Radar image for a city."""
        return Image(data=b"\x89PNG", format="png")

    return server


def call(name: str, call_id: str, **arguments: Any) -> dict[str, Any]:
    return {"name": name, "args": arguments, "id": call_id, "type": "tool_call"}


async def run_tools(tools: list[BaseTool], request: AIMessage) -> list[ToolMessage]:
    graph = StateGraph(MessagesState)
    graph.add_node("tools", ToolNode(tools))
    graph.add_edge(START, "tools")
    graph.add_edge("tools", END)
    result = await graph.compile().ainvoke({"messages": [request]})
    return result["messages"][1:]


async def routed_tools(runtime: MCPRuntime, query: str) -> list[BaseTool]:
    routed = await runtime.route_tools(RouteToolsRequest(query=query, limit=10))
    return [to_langchain_tool(tool) for tool in routed]


async def test_tool_node_runs_tools_of_several_servers_in_parallel() -> None:
    async with MCPRuntime() as runtime:
        policy = RefreshPolicy(on_register=True)
        for server_id, server in (("demo", demo_server()), ("weather", weather_server())):
            await runtime.register(
                RegisterServerRequest(server_id=server_id, target=server, refresh=policy)
            )
        tools = await routed_tools(runtime, "add numbers, weather forecast, radar, fail")
        assert {tool.name for tool in tools} == {
            "demo_add",
            "demo_fail",
            "weather_forecast",
            "weather_radar",
        }
        request = AIMessage(
            content="",
            tool_calls=[
                call("demo_add", "1", a=2, b=3),
                call("weather_forecast", "2", city="Oslo"),
                call("weather_radar", "3", city="Oslo"),
                call("demo_fail", "4", reason="out of stock"),
                call("demo_add", "5", a="not a number", b=1),
            ],
        )
        messages = await run_tools(tools, request)
        added, forecast, radar, failed, invalid = messages
        assert all(isinstance(message, ToolMessage) for message in messages)
        assert [m.tool_call_id for m in messages] == ["1", "2", "3", "4", "5"]
        assert (added.status, added.artifact) == ("success", {"result": 5})
        assert forecast.artifact == {"city": "Oslo", "temp": 21}
        [image] = radar.content
        assert isinstance(image, dict)
        assert image["type"] == "image"
        assert image["mime_type"] == "image/png"
        assert failed.status == "error"
        assert "out of stock" in str(failed.content)
        assert invalid.status == "error"

        # A server that goes away mid-conversation becomes an error the model can see.
        await runtime.unregister(ServerRequest(server_id="weather"))
        retry = AIMessage(content="", tool_calls=[call("weather_forecast", "6", city="Oslo")])
        [gone] = await run_tools(tools, retry)
        assert gone.status == "error"
        assert "weather" in str(gone.content)


async def test_graph_loops_between_model_and_routed_tools() -> None:
    async with MCPRuntime() as runtime:
        await runtime.register(
            RegisterServerRequest(
                server_id="demo", target=demo_server(), refresh=RefreshPolicy(on_register=True)
            )
        )
        tools = await routed_tools(runtime, "add two integers")
        replies = iter(
            [
                AIMessage(content="", tool_calls=[call("demo_add", "1", a=40, b=2)]),
                AIMessage(content="The answer is 42."),
            ]
        )

        async def model(state: MessagesState) -> dict[str, Any]:
            return {"messages": [next(replies)]}

        graph = StateGraph(MessagesState)
        graph.add_node("model", model)
        graph.add_node("tools", ToolNode(tools))
        graph.add_edge(START, "model")
        graph.add_conditional_edges("model", tools_condition, {"tools": "tools", END: END})
        graph.add_edge("tools", "model")
        result = await graph.compile().ainvoke({"messages": [HumanMessage("what is 40 + 2?")]})
        _, _, tool_message, final = result["messages"]
        assert isinstance(tool_message, ToolMessage)
        assert tool_message.artifact == {"result": 42}
        assert final.content == "The answer is 42."
