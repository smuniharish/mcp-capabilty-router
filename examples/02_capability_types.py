"""Route tools, resources, and prompts through the same runtime.

All three kinds of MCP capability are indexed together, retrieved by type, and
used through their own operation.
"""

import asyncio

from common import billing_server

from mcp_capability_router import (
    CapabilityRequest,
    CapabilityType,
    ExecuteRequest,
    MCPRuntime,
    Prompt,
    PromptRequest,
    RefreshPolicy,
    RegisterServerRequest,
    RetrieveRequest,
)


async def main() -> None:
    async with MCPRuntime() as runtime:
        await runtime.register(
            RegisterServerRequest(
                server_id="billing",
                target=billing_server(),
                refresh=RefreshPolicy(on_register=True),
            )
        )
        for capability in await runtime.retrieve(RetrieveRequest(query="", limit=10)):
            print(f"{capability.type:<8} {capability.capability_id}")

        [tool] = await runtime.retrieve(
            RetrieveRequest(query="refund an invoice", type=CapabilityType.TOOL, limit=1)
        )
        print(f"\ntool {tool.name} is destructive: {tool.metadata['annotations']}")
        result = await runtime.execute(
            ExecuteRequest(
                capability_id=tool.capability_id, arguments={"invoice_id": "inv-1", "amount": 200}
            )
        )
        print(f"refund: {result.data}")

        [policy] = await runtime.retrieve(
            RetrieveRequest(query="refund policy", type=CapabilityType.RESOURCE, limit=1)
        )
        [contents] = await runtime.read_resource(
            CapabilityRequest(capability_id=policy.capability_id)
        )
        print(f"\n{policy.name} ({contents.mime_type}):\n{contents.text}")

        [prompt] = await runtime.retrieve(
            RetrieveRequest(query="explain an invoice", type=CapabilityType.PROMPT, limit=1)
        )
        assert isinstance(prompt, Prompt)
        print(f"\nprompt arguments: {[argument.name for argument in prompt.arguments]}")
        rendered = await runtime.get_prompt(
            PromptRequest(capability_id=prompt.capability_id, arguments={"invoice_id": "inv-2"})
        )
        for message in rendered.messages:
            print(f"{message.role}: {message.content.text}")


if __name__ == "__main__":
    asyncio.run(main())
