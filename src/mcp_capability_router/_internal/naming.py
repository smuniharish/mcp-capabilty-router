"""Qualified tool names: the names a model sees when tools of several servers mix."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable


def qualified_tool_name(server_id: str, name: str) -> str:
    """Return the tool name shown to a model when tools of several servers mix."""
    return f"{server_id}_{name}"


def split_qualified_tool_name(qualified: str, server_ids: Iterable[str]) -> list[tuple[str, str]]:
    """Return every `(server_id, name)` pair that `qualified` can stand for."""
    return [
        (server_id, qualified[len(server_id) + 1 :])
        for server_id in server_ids
        if qualified.startswith(f"{server_id}_") and len(qualified) > len(server_id) + 1
    ]
