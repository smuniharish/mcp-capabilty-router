"""Route a request to the right tool of an MCP server.

Registers an MCP server, discovers its capabilities, retrieves the tool that
matches a request, and calls it.
"""

import asyncio

from common import crm_server

from mcp_capability_router import (
    ExecuteRequest,
    MCPRuntime,
    RefreshPolicy,
    RegisterServerRequest,
    RetrieveRequest,
)


async def main() -> None:
    async with MCPRuntime() as runtime:
        await runtime.register(
            RegisterServerRequest(
                server_id="crm", target=crm_server(), refresh=RefreshPolicy(on_register=True)
            )
        )
        [match] = await runtime.retrieve(RetrieveRequest(query="find a customer by name", limit=1))
        print(f"best match: {match.capability_id}")

        result = await runtime.execute(
            ExecuteRequest(capability_id=match.capability_id, arguments={"query": "acme"})
        )
        print(f"result: {result.data}")


if __name__ == "__main__":
    asyncio.run(main())
