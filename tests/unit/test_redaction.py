"""Credentials never appear in representations, errors, logs, or telemetry."""

from __future__ import annotations

import logging
import traceback
from typing import TYPE_CHECKING, Any

import httpx2
import pytest
from fastmcp.server.auth import StaticTokenVerifier
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from pydantic import ValidationError

from mcp_capability_router import (
    CapabilityRequest,
    ExecuteRequest,
    FastMCPConfig,
    GatewayConfig,
    MCPRuntime,
    OpenTelemetryConfig,
    Operation,
    OperationContext,
    PromptRequest,
    RefreshPolicy,
    RegisterServerRequest,
    ResourceTemplateRequest,
    RuntimeConfig,
    ServerConnectionError,
    ServerRequest,
)
from mcp_capability_router._internal.translation import redact_secrets, translate_error
from tests.support import FakeAdapter, mcp_resource

if TYPE_CHECKING:
    from collections.abc import Iterable

TOKEN = "test-token-123"
PASSWORD = "super-secret-password"
CLIENT_SECRET = "private-client-secret"
SECRETS = (TOKEN, PASSWORD, CLIENT_SECRET)
URL = f"https://admin:{PASSWORD}@mcp.example.com/mcp?token={TOKEN}#client_secret={CLIENT_SECRET}"
OPTIONS = {
    "auth": TOKEN,
    "headers": {"Authorization": f"Bearer {TOKEN}", "X-Client-Secret": CLIENT_SECRET},
}


def assert_hidden(*texts: str) -> None:
    for text in texts:
        for secret in SECRETS:
            assert secret not in text


def everything(error: BaseException) -> str:
    return "".join(traceback.format_exception(error))


class TestRepresentations:
    def test_server_configuration(self) -> None:
        request = RegisterServerRequest(server_id="crm", target=URL, client_options=OPTIONS)
        assert_hidden(repr(request), str(request))
        assert_hidden(repr(FastMCPConfig(target=URL, client_options=OPTIONS)))

    def test_gateway_configuration(self) -> None:
        verifier = StaticTokenVerifier(tokens={TOKEN: {"client_id": "app", "scopes": []}})
        config = GatewayConfig(server_options={"auth": verifier, "instructions": CLIENT_SECRET})
        assert_hidden(repr(config), str(config))
        coded = GatewayConfig(mode="code", code_mode_options={"sandbox_provider": PASSWORD})
        assert_hidden(repr(coded))
        assert "mode='code'" in repr(coded)

    def test_operation_arguments(self) -> None:
        arguments = {"api_key": TOKEN, "password": PASSWORD}
        assert_hidden(
            repr(ExecuteRequest(capability_id="crm:tool:login", arguments=arguments)),
            repr(PromptRequest(capability_id="crm:prompt:login", arguments=arguments)),
            repr(ResourceTemplateRequest(capability_id="crm:resource_template:x", arguments={})),
            repr(
                OperationContext(
                    server_id="crm", operation=Operation.CALL_TOOL, arguments=arguments
                )
            ),
        )
        assert "crm:tool:login" in repr(
            ExecuteRequest(capability_id="crm:tool:login", arguments=arguments)
        )

    def test_nested_authentication(self) -> None:
        nested = {"auth": {"oauth": [{"client_secret": CLIENT_SECRET, "token": TOKEN}]}}
        assert_hidden(
            repr(RegisterServerRequest(server_id="crm", target=URL, client_options=nested)),
            repr(FastMCPConfig(target={"mcpServers": {"crm": {"url": URL}}})),
            repr(GatewayConfig(server_options={"auth": nested})),
        )


class TestMessages:
    @pytest.mark.parametrize(
        "url",
        [
            URL,
            f"https://admin:{PASSWORD}/{TOKEN}@mcp.example.com/mcp",
            f"https://admin:{PASSWORD}/x#y?{TOKEN}@mcp.example.com/mcp",
            f"https://admin:{PASSWORD}@{TOKEN}@mcp.example.com/mcp",
            f"'https://{TOKEN}@mcp.example.com:8443/mcp'",
            f"wss://mcp.example.com/mcp?a=1&api_key={TOKEN}",
        ],
    )
    def test_messages_keep_the_host_but_no_credentials(self, url: str) -> None:
        redacted = redact_secrets(f"request to {url} failed")
        assert "mcp.example.com" in redacted
        assert_hidden(redacted)

    def test_queries_with_at_signs_keep_the_host(self) -> None:
        redacted = redact_secrets(f"https://mcp.example.com/x?email=a@b.com&token={TOKEN}")
        assert redacted == "https://mcp.example.com/x"

    @pytest.mark.parametrize(
        "url",
        ["https://example.com/users/@alice", "file:///notes/a@b.txt", "https://[::1]:8080/mcp"],
    )
    def test_ordinary_urls_are_unchanged(self, url: str) -> None:
        assert redact_secrets(url) == url

    @pytest.mark.parametrize(
        "text",
        [
            f"Authorization: Bearer {TOKEN}",
            f"authorization=Basic {TOKEN}",
            f"rejected bearer {TOKEN} for crm",
            f"password={PASSWORD}; retrying",
            f"{{'X-Api-Key': '{TOKEN}', 'client_secret': \"{CLIENT_SECRET}\"}}",
            f"PGPASSWORD={PASSWORD}",
        ],
    )
    def test_labelled_credentials_are_hidden(self, text: str) -> None:
        assert_hidden(redact_secrets(text))

    def test_prose_is_unchanged(self) -> None:
        text = "a basic example: the token expired, check passwords; max_tokens=5"
        assert redact_secrets(text) == text


class TestValidationErrors:
    @pytest.mark.parametrize(
        "build",
        [
            lambda: RegisterServerRequest(server_id="bad id", target=URL, client_options=OPTIONS),
            lambda: RegisterServerRequest(server_id="crm", target=42, client_options=OPTIONS),  # type: ignore[arg-type]
            lambda: GatewayConfig(name="", server_options={"auth": TOKEN}),
            lambda: GatewayConfig(server_options={"name": TOKEN, "auth": PASSWORD}),
            lambda: GatewayConfig(mode="tools", code_mode_options={"key": CLIENT_SECRET}),  # type: ignore[arg-type]
            lambda: ExecuteRequest(capability_id="", arguments={"api_key": TOKEN}),
            lambda: PromptRequest(capability_id="crm:prompt:p", arguments={"key": [PASSWORD]}),  # type: ignore[dict-item]
            lambda: RegisterServerRequest(server_id="crm", target=URL, client_options=[TOKEN]),  # type: ignore[arg-type]
            lambda: FastMCPConfig(target=URL, client_options=PASSWORD),  # type: ignore[arg-type]
            lambda: GatewayConfig(server_options=[("auth", {"token": TOKEN})]),  # type: ignore[arg-type]
        ],
    )
    def test_never_repeat_values(self, build: Any) -> None:
        with pytest.raises(ValidationError) as caught:
            build()
        assert_hidden(str(caught.value), repr(caught.value), everything(caught.value))


class TestErrors:
    def test_transport_errors_drop_the_chain_that_names_credentials(self) -> None:
        request = httpx2.Request("POST", URL)
        response = httpx2.Response(401, request=request)
        error = httpx2.HTTPStatusError(
            f"Unauthorized for url '{URL}'", request=request, response=response
        )
        translated = translate_error(error)
        assert "https://mcp.example.com/mcp" in str(translated)
        assert translated.__cause__ is None
        assert translated.__suppress_context__
        assert_hidden(str(translated), everything(translated))

    def test_other_errors_keep_their_chain(self) -> None:
        error = httpx2.ConnectError("refused by https://mcp.example.com/mcp")
        translated = translate_error(error)
        assert translated.__cause__ is error

    async def test_unreachable_servers_do_not_disclose_their_url(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        target = f"http://admin:{PASSWORD}@127.0.0.1:9/mcp?token={TOKEN}#{CLIENT_SECRET}"
        config = RuntimeConfig(telemetry=OpenTelemetryConfig(tracer_provider=provider))
        caplog.set_level(logging.DEBUG, logger="mcp_capability_router")
        async with MCPRuntime(config) as runtime:
            await runtime.register(
                RegisterServerRequest(
                    server_id="crm",
                    target=target,
                    client_options={"timeout": 5},
                    refresh=RefreshPolicy(on_server_change=True),
                )
            )
            with pytest.raises(ServerConnectionError) as caught:
                await runtime.connect(ServerRequest(server_id="crm"))
            assert_hidden(str(caught.value), everything(caught.value))
            assert_hidden(repr(runtime), str(runtime.health))
        assert_hidden(caplog.text, *_span_texts(exporter))


class TestTelemetry:
    async def test_resource_uris_lose_their_credentials(self) -> None:
        exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        uri = f"https://admin:{PASSWORD}@files.example.com/report?token={TOKEN}"
        adapter = FakeAdapter(resources=[mcp_resource(uri, "report")])
        config = RuntimeConfig(telemetry=OpenTelemetryConfig(tracer_provider=provider))
        async with MCPRuntime(config) as runtime:
            await runtime.register(
                RegisterServerRequest(
                    server_id="crm",
                    adapter_factory=lambda: adapter,
                    refresh=RefreshPolicy(on_register=True),
                )
            )
            await runtime.read_resource(CapabilityRequest(capability_id=f"crm:resource:{uri}"))
        texts = _span_texts(exporter)
        assert any("https://files.example.com/report" in text for text in texts)
        assert_hidden(*texts)


def _span_texts(exporter: InMemorySpanExporter) -> Iterable[str]:
    for span in exporter.get_finished_spans():
        yield span.name
        yield repr(dict(span.attributes or {}))
        yield span.status.description or ""
        for event in span.events:
            yield repr(dict(event.attributes or {}))
