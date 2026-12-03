"""Run the examples that need a model with scripted models instead.

The examples themselves run against real models when their environment variable
is set; these tests verify their wiring in every test run.
"""

from __future__ import annotations

import gc
import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from langchain_core.embeddings import DeterministicFakeEmbedding
from langchain_core.messages import AIMessage
from openai.types.chat import ChatCompletion
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.trace import SpanContext, SpanKind

from mcp_capability_router.integrations.langchain import LangChainEmbedder
from tests.langchain_support import ScriptedChatModel

if TYPE_CHECKING:
    from types import ModuleType

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"


def load(name: str) -> ModuleType:
    if str(EXAMPLES) not in sys.path:
        sys.path.insert(0, str(EXAMPLES))
    spec = importlib.util.spec_from_file_location(name.removesuffix(".py"), EXAMPLES / name)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def call(name: str, args: dict[str, Any], call_id: str) -> dict[str, Any]:
    return {"name": name, "args": args, "id": call_id, "type": "tool_call"}


def test_trace_tree_has_stable_order_for_concurrent_children(
    capsys: pytest.CaptureFixture[str],
) -> None:
    root_context = SpanContext(trace_id=1, span_id=1, is_remote=False)
    root = ReadableSpan("discover", context=root_context, kind=SpanKind.CLIENT, start_time=1)
    module = load("16_opentelemetry.py")
    outputs = []
    for first_start, second_start in ((2, 3), (3, 2)):
        first = ReadableSpan(
            "tools/list",
            context=SpanContext(trace_id=1, span_id=2, is_remote=False),
            parent=root_context,
            kind=SpanKind.CLIENT,
            start_time=first_start,
        )
        second = ReadableSpan(
            "resources/list",
            context=SpanContext(trace_id=1, span_id=3, is_remote=False),
            parent=root_context,
            kind=SpanKind.CLIENT,
            start_time=second_start,
        )
        module.print_tree((root, first, second))
        outputs.append(capsys.readouterr().out)
    assert outputs[0] == outputs[1]
    assert outputs[0].splitlines() == [
        "discover [client, ]",
        "  resources/list [client, ]",
        "  tools/list [client, ]",
    ]


async def test_semantic_retrieval(capsys: pytest.CaptureFixture[str]) -> None:
    embedder = LangChainEmbedder(DeterministicFakeEmbedding(size=32))
    await load("08_semantic_retrieval.py").main(embedder)
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 3
    assert all(
        line.count(":tool:") + line.count(":resource:") + line.count(":prompt:") == 2
        for line in lines
    )


# qdrant-client's local persistence, which RetrievalLoom uses for vectors in a data
# directory, leaks the probe connection it opens on first use. Collect it here, while
# the warning is filtered, instead of in whichever test runs next.
@pytest.mark.filterwarnings(
    "ignore:Exception ignored while finalizing database connection"
    "|Exception ignored in. <sqlite3.Connection"
    ":pytest.PytestUnraisableExceptionWarning"
)
async def test_durable_index(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    embedder = LangChainEmbedder(DeterministicFakeEmbedding(size=32))
    await load("18_durable_index.py").main(tmp_path, embedder)
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 4
    assert lines[0].removeprefix("first") == lines[2].removeprefix("restarted")
    assert lines[1] != "first: embedded 0 capability texts"
    assert lines[3] == "restarted: embedded 0 capability texts"
    gc.collect()


async def test_agent_middleware(capsys: pytest.CaptureFixture[str]) -> None:
    model = ScriptedChatModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[call("billing_list_invoices", {"customer_id": "c-100"}, "1")],
            ),
            AIMessage(content="Customer c-100 has one paid invoice, inv-1."),
        ]
    )
    await load("10_agent_middleware.py").main(model)
    assert capsys.readouterr().out.splitlines() == [
        "called billing_list_invoices: success",
        "answer: Customer c-100 has one paid invoice, inv-1.",
    ]
    assert "billing_list_invoices" in model.calls[0]


async def test_deep_agent(capsys: pytest.CaptureFixture[str]) -> None:
    model = ScriptedChatModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[call("crm_search_customers", {"query": "globex"}, "1")],
            ),
            AIMessage(
                content="",
                tool_calls=[call("billing_list_invoices", {"customer_id": "c-200"}, "2")],
            ),
            AIMessage(content="Globex has one open invoice, inv-2."),
        ]
    )
    await load("11_deep_agent.py").main(model)
    assert capsys.readouterr().out.splitlines() == [
        "routed tools called: ['crm_search_customers', 'billing_list_invoices']",
        "answer: Globex has one open invoice, inv-2.",
    ]


async def test_agent_swarm(capsys: pytest.CaptureFixture[str]) -> None:
    model = ScriptedChatModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[call("search_customers", {"query": "acme"}, "1")],
            ),
            AIMessage(content="", tool_calls=[call("transfer_to_billing", {}, "2")]),
            AIMessage(
                content="",
                tool_calls=[call("issue_refund", {"invoice_id": "inv-1", "amount": 100}, "3")],
            ),
            AIMessage(content="Refunded 100 of inv-1 for Acme Corp."),
        ]
    )
    await load("12_agent_swarm.py").main(model)
    assert capsys.readouterr().out.splitlines() == [
        "called search_customers: success",
        "called transfer_to_billing: success",
        "called issue_refund: success",
        "answer: Refunded 100 of inv-1 for Acme Corp.",
    ]


async def test_gateway_agent(capsys: pytest.CaptureFixture[str]) -> None:
    model = ScriptedChatModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[call("search_tools", {"query": "refund an invoice"}, "1")],
            ),
            AIMessage(
                content="",
                tool_calls=[
                    call(
                        "call_tool",
                        {
                            "name": "billing_issue_refund",
                            "arguments": {"invoice_id": "inv-1", "amount": 100},
                        },
                        "2",
                    )
                ],
            ),
            AIMessage(content="Refunded 100 of inv-1."),
        ]
    )
    await load("23_gateway_agent.py").main(model)
    assert capsys.readouterr().out.splitlines() == [
        "called search_tools: success",
        "called call_tool: success",
        "answer: Refunded 100 of inv-1.",
    ]


def completion(message: dict[str, Any]) -> ChatCompletion:
    return ChatCompletion.model_validate(
        {
            "id": "chatcmpl-1",
            "object": "chat.completion",
            "created": 0,
            "model": "scripted",
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "tool_calls" if "tool_calls" in message else "stop",
                    "message": {"role": "assistant", **message},
                }
            ],
        }
    )


def function_call(call_id: str, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments)},
    }


class ScriptedOpenAI:
    def __init__(self, responses: list[ChatCompletion]) -> None:
        self.responses = responses
        self.requests: list[dict[str, Any]] = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    async def create(self, **request: Any) -> ChatCompletion:
        self.requests.append(request)
        return self.responses.pop(0)


async def test_any_framework(capsys: pytest.CaptureFixture[str]) -> None:
    client = ScriptedOpenAI(
        [
            completion(
                {
                    "content": None,
                    "tool_calls": [
                        function_call("1", "crm_search_customers", {"query": "globex"}),
                        function_call("2", "unknown_tool", {}),
                    ],
                }
            ),
            completion(
                {
                    "content": None,
                    "tool_calls": [
                        function_call("3", "billing_list_invoices", {"customer_id": "c-200"})
                    ],
                }
            ),
            completion({"content": "Globex has one open invoice, inv-2."}),
        ]
    )
    await load("22_any_framework.py").main(client, "scripted")
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith("routed tools: [")
    assert "crm_search_customers" in lines[0]
    assert "billing_list_invoices" in lines[0]
    assert lines[1:] == [
        "called crm_search_customers",
        "called unknown_tool",
        "called billing_list_invoices",
        "answer: Globex has one open invoice, inv-2.",
    ]
    tool_messages = [m for m in client.requests[-1]["messages"] if m["role"] == "tool"]
    assert "Globex" in tool_messages[0]["content"]
    assert tool_messages[1]["content"] == "error: no tool named 'unknown_tool'"
    assert "inv-2" in tool_messages[2]["content"]


class TestLangGraphComplete:
    """The complete LangGraph workflow of example 28 handles every outcome explicitly."""

    @staticmethod
    def directory(answer: Any) -> Any:
        from fastmcp import FastMCP
        from fastmcp.exceptions import ToolError

        server = FastMCP("directory")

        @server.tool
        def find_server(topic: str) -> Any:
            """Name the MCP server that owns a topic."""
            if isinstance(answer, Exception):
                raise ToolError(str(answer))
            return answer

        return server

    @staticmethod
    async def runtime(directory: Any) -> Any:
        from mcp_capability_router import MCPRuntime, RefreshPolicy, RegisterServerRequest

        module = load("28_langgraph_complete.py")
        runtime = MCPRuntime()
        for server_id, server in (("crm", module.crm_server()), ("directory", directory)):
            await runtime.register(
                RegisterServerRequest(
                    server_id=server_id, target=server, refresh=RefreshPolicy(on_register=True)
                )
            )
        return module, runtime

    @staticmethod
    def refund() -> dict[str, Any]:
        from mcp_capability_router import CapabilityType

        return {
            "request": "refund a paid invoice",
            "kind": CapabilityType.TOOL,
            "arguments": {"invoice_id": "inv-1", "amount": 50},
        }

    async def test_runs_every_capability_kind(self, capsys: pytest.CaptureFixture[str]) -> None:
        await load("28_langgraph_complete.py").main()
        out = capsys.readouterr().out
        for expected in (
            "crm:tool:search_customers -> [",
            'crm:resource:crm://schema/customer -> {"id": "string"',
            "crm:prompt:follow_up -> Write a short, friendly follow-up email to Acme Corp",
            "registered 'billing', named by the directory",
            'billing:tool:issue_refund -> {"invoice_id":"inv-1","refunded":50}',
            "crm:tool:update_customer_email failed: ToolExecutionError:",
            "crm:prompt:follow_up failed: InvalidRequestError: prompt 'follow_up' requires",
            "crm:tool:merge_customers -> merged c-200 into c-100",
        ):
            assert expected in out

    @pytest.mark.parametrize(
        ("answer", "error"),
        [
            ({"server_id": "payments"}, "server 'payments' is not allowed"),
            ({"server": "billing"}, "the directory named no server"),
            ("billing", "the directory named no server"),
            ({"server_id": 7}, "the directory named no server"),
            (RuntimeError("directory offline"), "ToolExecutionError"),
        ],
        ids=["untrusted", "missing", "text", "not-a-string", "failing"],
    )
    async def test_untrusted_or_invalid_directory_answers_register_nothing(
        self, answer: Any, error: str
    ) -> None:
        module, runtime = await self.runtime(self.directory(answer))
        async with runtime:
            state = await module.build_workflow(runtime).ainvoke(self.refund())
            assert state["discovered"] is True
            assert state["answer"].startswith("no match failed: ")
            assert error in state["answer"]
            assert sorted(runtime.servers) == ["crm", "directory"]

    async def test_failed_registration_is_reported(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from mcp_capability_router import ConfigurationError

        module, runtime = await self.runtime(self.directory({"server_id": "billing"}))

        async def refuse(request: Any) -> None:
            msg = f"refused {request.server_id}"
            raise ConfigurationError(msg)

        async with runtime:
            monkeypatch.setattr(runtime, "register", refuse)
            state = await module.build_workflow(runtime).ainvoke(self.refund())
            assert state["answer"] == "no match failed: ConfigurationError: refused billing"
            assert "billing" not in runtime.servers

    async def test_each_request_starts_from_a_fresh_state(self) -> None:
        from mcp_capability_router import CapabilityType

        module, runtime = await self.runtime(self.directory({"server_id": "billing"}))
        async with runtime:
            workflow = module.build_workflow(runtime)
            prompt = {"request": "draft a follow-up email", "kind": CapabilityType.PROMPT}
            failed = await workflow.ainvoke({**prompt, "arguments": {"customer_name": "Globex"}})
            assert "InvalidRequestError" in failed["error"]
            rendered = await workflow.ainvoke(
                {**prompt, "arguments": {"customer_name": "Globex", "topic": "pricing"}}
            )
            assert "error" not in rendered
            assert "Globex" in rendered["answer"]
            refunded = await workflow.ainvoke(self.refund())
            again = await workflow.ainvoke(self.refund())
            assert refunded["discovered"] is True
            assert "discovered" not in again
            assert refunded["answer"] == again["answer"]
            assert again["answer"].startswith("billing:tool:issue_refund -> ")

    async def test_closing_the_runtime_ends_the_workflow_cleanly(self) -> None:
        import asyncio

        from mcp_capability_router import CapabilityType

        module, runtime = await self.runtime(self.directory({"server_id": "billing"}))
        workflow = module.build_workflow(runtime)
        await workflow.ainvoke(self.refund())
        await runtime.close()
        state = await workflow.ainvoke(
            {"request": "search customers", "kind": CapabilityType.TOOL, "arguments": {}}
        )
        assert "RuntimeClosedError" in state["answer"]
        assert not [
            task
            for task in asyncio.all_tasks()
            if task.get_name().startswith("mcp-capability-router")
        ]
