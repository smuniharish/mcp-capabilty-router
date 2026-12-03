"""The default, in-process capability registry."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .contracts import CapabilityRegistry, RegistryListRequest

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from .models import Capability, CapabilityType


class InMemoryRegistry(CapabilityRegistry):
    """Keeps capability metadata in process memory.

    Lookups by ID take constant time. Listing takes time proportional to the
    capabilities returned, whether filtered by server, by type, or by both,
    since each filter has its own index; only an unfiltered listing copies
    every capability. Each change updates the indexes in constant average time,
    and removing a server takes time proportional to its capabilities. Every method
    completes without suspending, so concurrent coroutines always observe a
    consistent registry without locking.

    Each runtime owns its registry: closing the runtime clears it.
    """

    def __init__(self) -> None:
        """Create an empty registry."""
        self._items: dict[str, Capability] = {}
        # Secondary indexes, keyed like the `list` filters, in insertion order.
        self._by_server: dict[str, dict[str, Capability]] = {}
        self._by_type: dict[CapabilityType, dict[str, Capability]] = {}
        self._by_server_type: dict[tuple[str, CapabilityType], dict[str, Capability]] = {}

    async def upsert_many(self, capabilities: Iterable[Capability]) -> None:
        """Insert or replace `capabilities`, keyed by `capability_id`."""
        for capability in capabilities:
            key = capability.capability_id
            self._discard(key)
            self._items[key] = capability
            server_id, kind = capability.server_id, capability.type
            self._by_server.setdefault(server_id, {})[key] = capability
            self._by_type.setdefault(kind, {})[key] = capability
            self._by_server_type.setdefault((server_id, kind), {})[key] = capability

    async def remove(self, capability_id: str) -> None:
        """Remove one capability; do nothing if it is not stored."""
        self._discard(capability_id)

    async def remove_server(self, server_id: str) -> None:
        """Remove every capability of the server `server_id`."""
        for capability_id in list(self._by_server.get(server_id, ())):
            self._discard(capability_id)

    async def get(self, capability_id: str) -> Capability | None:
        """Return the capability `capability_id`, or `None` if it is not stored."""
        return self._items.get(capability_id)

    async def get_many(self, capability_ids: Iterable[str]) -> dict[str, Capability]:
        """Return the stored capabilities among `capability_ids`, by ID."""
        items = self._items
        return {
            capability_id: items[capability_id]
            for capability_id in capability_ids
            if capability_id in items
        }

    async def list(self, request: RegistryListRequest | None = None) -> Sequence[Capability]:
        """Return the stored capabilities, optionally filtered by server and type."""
        request = request if request is not None else RegistryListRequest()
        server_id, kind = request.server_id, request.type
        if server_id is None:
            source = self._items if kind is None else self._by_type.get(kind, {})
        elif kind is None:
            source = self._by_server.get(server_id, {})
        else:
            source = self._by_server_type.get((server_id, kind), {})
        return list(source.values())

    async def close(self) -> None:
        """Remove every capability."""
        self._items.clear()
        self._by_server.clear()
        self._by_type.clear()
        self._by_server_type.clear()

    def _discard(self, capability_id: str) -> None:
        previous = self._items.pop(capability_id, None)
        if previous is None:
            return
        server_id, kind = previous.server_id, previous.type
        _unindex(self._by_server, server_id, capability_id)
        _unindex(self._by_type, kind, capability_id)
        _unindex(self._by_server_type, (server_id, kind), capability_id)


def _unindex[K](index: dict[K, dict[str, Capability]], group: K, capability_id: str) -> None:
    members = index[group]
    del members[capability_id]
    if not members:
        del index[group]
