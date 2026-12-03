"""Tests of the public package surface."""

from __future__ import annotations

import inspect
import subprocess
import sys

import pytest
from pydantic import ValidationError

import mcp_capability_router
from mcp_capability_router import MCPRuntime
from mcp_capability_router._internal.model import FrozenModel

CORE_ONLY = """
import sys
import mcp_capability_router
from mcp_capability_router import gateway, retrieval
integrations = {"langchain", "langchain_core", "langgraph"}
print(",".join(sorted(name for name in sys.modules if name.split(".")[0] in integrations)))
"""


def test_exports_are_importable() -> None:
    for name in mcp_capability_router.__all__:
        assert getattr(mcp_capability_router, name) is not None


def test_core_imports_no_integration_or_extra() -> None:
    completed = subprocess.run(  # noqa: S603 - runs this interpreter on a fixed script
        [sys.executable, "-c", CORE_ONLY],
        capture_output=True,
        text=True,
        check=True,
        timeout=120,
    )
    assert completed.stdout.strip() == ""


def _operations() -> list[str]:
    return [
        name for name, _ in inspect.getmembers(MCPRuntime, inspect.isfunction) if name[0] != "_"
    ]


@pytest.mark.parametrize("name", _operations())
def test_runtime_operations_take_one_frozen_request(name: str) -> None:
    method = getattr(MCPRuntime, name)
    parameters = list(inspect.signature(method).parameters.values())[1:]
    assert len(parameters) <= 1, f"{name} takes {len(parameters)} inputs"
    if not parameters:
        return
    names = [part.strip() for part in str(parameters[0].annotation).split("|")]
    (request,) = [getattr(mcp_capability_router, part) for part in names if part != "None"]
    assert issubclass(request, FrozenModel)
    assert request.model_config.get("frozen") is True
    assert request.model_config.get("extra") == "forbid"


def test_requests_reject_unknown_fields_coercion_and_mutation() -> None:
    from mcp_capability_router import RetrieveRequest

    with pytest.raises(ValidationError, match="unexpected"):
        RetrieveRequest(query="q", unexpected=1)  # type: ignore[call-arg]
    with pytest.raises(ValidationError, match="limit"):
        RetrieveRequest(query="q", limit="5")  # type: ignore[arg-type]
    request = RetrieveRequest(query="q")
    with pytest.raises(ValidationError):
        request.query = "other"  # type: ignore[misc]


def test_exports_hide_implementation_helpers() -> None:
    public = set(mcp_capability_router.__all__)
    assert not {name for name in public if name.startswith("_") and name != "__version__"}
    assert "make_capability_id" not in public
    assert "FrozenModel" not in public
