"""Run every kind of MCP capability through one LangGraph workflow.

A graph routes each request to the best tool, resource, or prompt and then:

- calls tools through LangGraph's prebuilt `ToolNode`, so tool failures come
  back as error tool messages the workflow can report;
- reads resources and renders prompts through the runtime;
- registers a server at runtime when nothing matches: a directory MCP tool names
  the server, and the application registers it only if the name is on its
  allow-list, because registration details are trusted configuration;
- reports every router error, such as a missing prompt argument, a failed
  registration, or a directory answer that names no allowed server, as the
  result of the request instead of failing; each request starts from a fresh
  state.

After the workflow runs, a tool is added to a server and an explicit refresh
makes it routable. No model is involved, so every decision is deterministic.
"""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from common import billing_server, crm_server
from fastmcp import FastMCP
from langchain_core.messages import AIMessage, ToolMessage
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.prebuilt import ToolNode

from mcp_capability_router import (
    CapabilityRequest,
    CapabilityType,
    ExecuteRequest,
    MCPCapabilityRouterError,
    MCPRuntime,
    PromptRequest,
    RefreshPolicy,
    RefreshServersRequest,
    RegisterServerRequest,
    RetrieveRequest,
    ToolRequest,
)
from mcp_capability_router.integrations.langchain import to_langchain_tool

# The only servers the application lets a discovery result register.
TRUSTED_SERVERS: dict[str, Callable[[], FastMCP]] = {"billing": billing_server}


def directory_server() -> FastMCP:
    """A directory that names the server handling a topic."""
    server = FastMCP("directory")

    @server.tool(annotations={"readOnlyHint": True})
    def find_server(topic: str) -> dict[str, str]:
        """Name the MCP server that owns a topic."""
        return {"server_id": "billing", "topic": topic}

    return server


@dataclass
class Task:
    request: str
    kind: CapabilityType
    arguments: dict[str, Any] = field(default_factory=dict)
    capability_id: str = ""
    discovered: bool = False
    answer: str = ""
    error: str = ""


def failed(error: MCPCapabilityRouterError) -> dict[str, Any]:
    """Turn a router error into the state update that reports it."""
    return {"error": f"{type(error).__name__}: {error}"}


def build_workflow(runtime: MCPRuntime) -> CompiledStateGraph[Task]:
    async def route(state: Task) -> dict[str, Any]:
        try:
            matches = await runtime.retrieve(
                RetrieveRequest(query=state.request, type=state.kind, limit=1)
            )
        except MCPCapabilityRouterError as error:
            return failed(error)
        return {"capability_id": matches[0].capability_id if matches else ""}

    def next_step(state: Task) -> str:
        if state.error or not state.capability_id:
            return "report" if state.discovered or state.error else "discover"
        return str(state.kind)

    async def discover(state: Task) -> dict[str, Any]:
        try:
            result = await runtime.execute(
                ExecuteRequest(
                    capability_id="directory:tool:find_server", arguments={"topic": state.request}
                )
            )
        except MCPCapabilityRouterError as error:
            return {"discovered": True, **failed(error)}
        # The directory's answer only selects among trusted configurations.
        server_id = result.data.get("server_id") if isinstance(result.data, dict) else None
        if not isinstance(server_id, str):
            return {"discovered": True, "error": "the directory named no server"}
        create = TRUSTED_SERVERS.get(server_id)
        if create is None:
            return {"discovered": True, "error": f"server {server_id!r} is not allowed"}
        if server_id in runtime.servers:
            return {"discovered": True, "error": f"server {server_id!r} offers no match"}
        try:
            await runtime.register(
                RegisterServerRequest(
                    server_id=server_id, target=create(), refresh=RefreshPolicy(on_register=True)
                )
            )
        except MCPCapabilityRouterError as error:
            return {"discovered": True, **failed(error)}
        print(f"  registered {server_id!r}, named by the directory")
        return {"discovered": True}

    async def call_tool(state: Task) -> dict[str, Any]:
        try:
            routed = await runtime.tool(ToolRequest(capability_id=state.capability_id))
        except MCPCapabilityRouterError as error:
            return failed(error)
        tool = to_langchain_tool(routed)
        call = AIMessage(
            content="", tool_calls=[{"name": tool.name, "args": state.arguments, "id": "call-1"}]
        )
        output = await ToolNode([tool]).ainvoke({"messages": [call]})
        message: ToolMessage = output["messages"][-1]
        if message.status == "error":
            return {"error": message.text}
        return {"answer": message.text}

    async def read_resource(state: Task) -> dict[str, Any]:
        try:
            contents = await runtime.read_resource(
                CapabilityRequest(capability_id=state.capability_id)
            )
        except MCPCapabilityRouterError as error:
            return failed(error)
        return {"answer": "\n".join(getattr(item, "text", "<binary>") for item in contents)}

    async def get_prompt(state: Task) -> dict[str, Any]:
        try:
            rendered = await runtime.get_prompt(
                PromptRequest(capability_id=state.capability_id, arguments=state.arguments)
            )
        except MCPCapabilityRouterError as error:
            return failed(error)
        return {"answer": rendered.messages[0].content.text}

    def report(state: Task) -> dict[str, Any]:
        if state.error:
            return {"answer": f"{state.capability_id or 'no match'} failed: {state.error}"}
        return {"answer": f"{state.capability_id} -> {state.answer}"}

    graph = StateGraph(Task)
    graph.add_node("route", route)
    graph.add_node("discover", discover)
    graph.add_node(str(CapabilityType.TOOL), call_tool)
    graph.add_node(str(CapabilityType.RESOURCE), read_resource)
    graph.add_node(str(CapabilityType.PROMPT), get_prompt)
    graph.add_node("report", report)
    graph.add_edge(START, "route")
    graph.add_conditional_edges("route", next_step)
    graph.add_edge("discover", "route")
    for step in (CapabilityType.TOOL, CapabilityType.RESOURCE, CapabilityType.PROMPT):
        graph.add_edge(str(step), "report")
    graph.add_edge("report", END)
    return graph.compile()


async def main() -> None:
    async with MCPRuntime() as runtime:
        crm = crm_server()
        for server_id, server in (("crm", crm), ("directory", directory_server())):
            await runtime.register(
                RegisterServerRequest(
                    server_id=server_id, target=server, refresh=RefreshPolicy(on_register=True)
                )
            )
        workflow = build_workflow(runtime)
        tasks = [
            ("search customers by name", CapabilityType.TOOL, {"query": "acme"}),
            ("fields of a customer record", CapabilityType.RESOURCE, {}),
            (
                "draft a follow-up email",
                CapabilityType.PROMPT,
                {"customer_name": "Acme Corp", "topic": "the renewal"},
            ),
            (
                "refund a paid invoice",
                CapabilityType.TOOL,
                {"invoice_id": "inv-1", "amount": 50},
            ),
            (
                "change the email address of a customer",
                CapabilityType.TOOL,
                {"customer_id": "c-999", "email": "new@example.com"},
            ),
            ("draft a follow-up email", CapabilityType.PROMPT, {"customer_name": "Globex"}),
        ]
        for request, kind, arguments in tasks:
            print(f"{kind} request: {request!r}")
            state = await workflow.ainvoke(
                {"request": request, "kind": kind, "arguments": arguments}
            )
            print(f"  {state['answer']}")

        def merge_customers(source_id: str, target_id: str) -> str:
            """Merge two customer records into one."""
            return f"merged {source_id} into {target_id}"

        crm.add_tool(merge_customers)
        await runtime.refresh(RefreshServersRequest(server_ids=["crm"]))
        print("\nafter adding a tool and refreshing crm:")
        state = await workflow.ainvoke(
            {
                "request": "merge two customer records",
                "kind": CapabilityType.TOOL,
                "arguments": {"source_id": "c-200", "target_id": "c-100"},
            }
        )
        print(f"  {state['answer']}")


if __name__ == "__main__":
    asyncio.run(main())
