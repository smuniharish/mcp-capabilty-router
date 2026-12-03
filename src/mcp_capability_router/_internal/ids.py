"""Capability IDs."""

from __future__ import annotations

from ..models import CapabilityType


def make_id(server_id: str, kind: CapabilityType, name: str) -> str:
    """Build the ID `<server_id>:<type>:<name>` of a discovered capability.

    `name` is the tool or prompt name, the resource URI, or the URI template.
    """
    return f"{server_id}:{CapabilityType(kind).value}:{name}"
