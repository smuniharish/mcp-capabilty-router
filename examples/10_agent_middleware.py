"""Give a LangChain agent only the MCP tools that each turn needs.

`CapabilityRoutingMiddleware` retrieves the tools that match the latest user
message and adds them to the model call; the agent starts without any tools.
Tool calls run through the runtime's resilience pipeline.

Requires the `langchain` extra and a chat model, named as for
`langchain.chat_models.init_chat_model`:

    MCP_ROUTER_EXAMPLE_MODEL=openai:gpt-5.4-mini   # and OPENAI_API_KEY
"""

import asyncio
import os

import httpx
from common import billing_server, crm_server, docs_server
from langchain.agents import create_agent
from langchain.chat_models import init_chat_model
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, ToolMessage

from mcp_capability_router import MCPRuntime, RefreshPolicy, RegisterServerRequest
from mcp_capability_router.integrations.langchain import (
    CapabilityRoutingConfig,
    CapabilityRoutingMiddleware,
)

QUESTION = "Which invoices does customer c-100 have?"


async def main(model: BaseChatModel) -> None:
    async with MCPRuntime() as runtime:
        policy = RefreshPolicy(on_register=True)
        for server_id, server in (
            ("crm", crm_server()),
            ("billing", billing_server()),
            ("docs", docs_server()),
        ):
            await runtime.register(
                RegisterServerRequest(server_id=server_id, target=server, refresh=policy)
            )

        agent = create_agent(
            model,
            tools=[],
            middleware=[
                CapabilityRoutingMiddleware(CapabilityRoutingConfig(runtime=runtime, limit=3))
            ],
            system_prompt="You are a support assistant. Use the tools to answer.",
        )
        result = await agent.ainvoke({"messages": [{"role": "user", "content": QUESTION}]})
        for message in result["messages"]:
            if isinstance(message, ToolMessage):
                print(f"called {message.name}: {message.status}")
        answer = result["messages"][-1]
        if isinstance(answer, AIMessage):
            print(f"answer: {answer.text}")


async def _run() -> None:
    # The model gets an HTTP client it does not own, so the example closes it.
    async with httpx.AsyncClient() as http_client:
        await main(
            init_chat_model(os.environ["MCP_ROUTER_EXAMPLE_MODEL"], http_async_client=http_client)
        )


if __name__ == "__main__":
    asyncio.run(_run())
