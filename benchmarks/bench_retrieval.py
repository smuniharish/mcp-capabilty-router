"""Measure how fast `LoomRetriever` starts, indexes a catalog, and answers queries.

Reports the engine's cold start, the first query over the catalog, which indexes
it, and the median of the queries that follow. The lexical mode ranks with BM25
only; the hybrid mode adds a fast deterministic stand-in for an embedding model,
so its numbers measure the retriever, not a model. Set
`MCP_ROUTER_EXAMPLE_EMBEDDINGS`, as for the examples, to add a mode with a real
embedding model on smaller catalogs.

With `--scale`, it measures `MCPRuntime.retrieve` end to end over 1,000 to
100,000 capabilities, one in ten a prompt, spread over 50 servers and then held
by one server. For each catalog it reports what the registry's `list` costs
unfiltered, by type, and by server and type; indexing; the median query over
the whole catalog, over one server, over the prompts only, and over the prompts
of one server; the query after one capability changed, after 1% of them
changed, and after 1% were deleted; 16 concurrent queries; replacing 1% of the
catalog in the registry and removing one server from it. In separate runs,
because tracing allocations slows indexing severalfold, it measures the memory
that the registry and the index retain, and the part of it that the registry's
secondary indexes take. It prints the environment first.

Usage:
    python benchmarks/bench_retrieval.py
    python benchmarks/bench_retrieval.py --scale
    MCP_ROUTER_EXAMPLE_EMBEDDINGS=sentence-transformers:models/bge-m3 \
        python benchmarks/bench_retrieval.py
"""

from __future__ import annotations

import asyncio
import dataclasses
import gc
import hashlib
import os
import platform
import statistics
import sys
import time
import tracemalloc
from pathlib import Path
from typing import TYPE_CHECKING

from mcp_capability_router import (
    CandidateRetrievalRequest,
    Capability,
    CapabilityType,
    Embedder,
    InMemoryRegistry,
    LoomRetriever,
    LoomRetrieverConfig,
    MCPAdapter,
    MCPRuntime,
    Prompt,
    RegisterServerRequest,
    RegistryListRequest,
    RetrieveRequest,
    RuntimeConfig,
    Tool,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

VERBS = ("read", "write", "search", "list", "delete", "create", "update", "send")
NOUNS = ("file", "issue", "invoice", "email", "page", "record", "branch", "image")
QUERIES = ("search issues", "send an email", "read a file", "update the invoice")
SIZES = (100, 1_000, 10_000)
SCALE_SIZES = (1_000, 10_000, 50_000, 100_000)
LAYOUTS = (50, 1)
MODEL_SIZES = (100, 1_000)
ROUNDS = 20


class HashEmbedder(Embedder):
    """A fast, deterministic stand-in for an embedding model."""

    async def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        return [await self.embed_query(text) for text in texts]

    async def embed_query(self, text: str) -> list[float]:
        digest = hashlib.sha256(text.encode()).digest()
        return [byte / 255 for byte in digest]


def catalog(size: int, servers: int = LAYOUTS[0]) -> list[Capability]:
    """Return `size` tools and prompts spread over `servers`; one in ten is a prompt."""
    capabilities: list[Capability] = []
    for index in range(size):
        verb, noun = VERBS[index % 8], NOUNS[index // 8 % 8]
        name, server_id = f"{verb}_{noun}_{index}", f"s{index % servers}"
        # Every server gets one prompt in ten, in each layout.
        prompt = index // LAYOUTS[0] % 10 == 9
        kind, label = (Prompt, "prompt") if prompt else (Tool, "tool")
        capabilities.append(
            kind(
                capability_id=f"{server_id}:{label}:{name}",
                server_id=server_id,
                name=name,
                description=f"{verb.title()} a {noun} by its ID.",
            )
        )
    return capabilities


def environment() -> str:
    """Describe the machine and the versions that the numbers depend on."""
    from importlib.metadata import version

    packages = ", ".join(
        f"{name} {version(name)}" for name in ("mcp-capability-router", "retrievalloom")
    )
    return (
        f"Python {platform.python_version()} on {platform.system()} {platform.release()} "
        f"({platform.machine()}, {os.cpu_count()} CPUs; {platform.processor() or 'unknown'}); "
        f"{packages}"
    )


def model_embedder() -> Embedder | None:
    """Load the examples' embedding model, if one is configured."""
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "examples"))
    from retrieval_models import load_embedder

    return load_embedder()


async def run(embedder: Embedder | None, size: int) -> tuple[float, float, float]:
    candidates = catalog(size)
    retriever = LoomRetriever(LoomRetrieverConfig(embedder=embedder, max_documents=size))
    try:
        started = time.perf_counter()
        await retriever.retrieve(
            CandidateRetrievalRequest(query=QUERIES[0], candidates=candidates[:1], limit=10)
        )
        startup = time.perf_counter() - started
        started = time.perf_counter()
        await retriever.retrieve(
            CandidateRetrievalRequest(query=QUERIES[0], candidates=candidates, limit=10)
        )
        indexing = time.perf_counter() - started
        samples = []
        for round_number in range(ROUNDS):
            query = QUERIES[round_number % len(QUERIES)]
            started = time.perf_counter()
            await retriever.retrieve(
                CandidateRetrievalRequest(query=query, candidates=candidates, limit=10)
            )
            samples.append(time.perf_counter() - started)
    finally:
        await retriever.close()
    return startup * 1000, indexing * 1000, statistics.median(samples) * 1000


def never_connects() -> MCPAdapter:
    msg = "retrieval does not connect to servers"
    raise RuntimeError(msg)


def median_ms(samples: list[float]) -> float:
    return statistics.median(samples) * 1000


async def timed_queries(runtime: MCPRuntime, request: RetrieveRequest) -> float:
    samples = []
    for _ in range(ROUNDS):
        started = time.perf_counter()
        await runtime.retrieve(request)
        samples.append(time.perf_counter() - started)
    return median_ms(samples)


def scale_runtime(candidates: Sequence[Capability]) -> tuple[InMemoryRegistry, MCPRuntime]:
    registry = InMemoryRegistry()
    retriever = LoomRetriever(LoomRetrieverConfig(max_documents=len(candidates)))
    return registry, MCPRuntime(RuntimeConfig(registry=registry, retriever=retriever))


async def register_servers(
    registry: InMemoryRegistry,
    runtime: MCPRuntime,
    capabilities: Sequence[Capability],
    servers: int,
) -> None:
    await registry.upsert_many(capabilities)
    for index in range(servers):
        await runtime.register(
            RegisterServerRequest(server_id=f"s{index}", adapter_factory=never_connects)
        )


async def memory_mb(size: int, servers: int) -> float:
    """Measure the memory that the registry and the index of `size` capabilities retain.

    Tracing every allocation slows indexing severalfold, so this runs apart from
    the timed measurements.
    """
    tracemalloc.start()
    try:
        baseline = tracemalloc.get_traced_memory()[0]
        candidates = catalog(size, servers)
        registry, runtime = scale_runtime(candidates)
        async with runtime:
            await register_servers(registry, runtime, candidates, servers)
            await runtime.retrieve(RetrieveRequest(query=QUERIES[0], limit=10))
            gc.collect()
            return (tracemalloc.get_traced_memory()[0] - baseline) / 2**20
    finally:
        tracemalloc.stop()


async def secondary_indexes_mb(size: int, servers: int) -> float:
    """Measure what the registry retains beyond one dictionary of its capabilities."""
    candidates = catalog(size, servers)

    async def retained(build: Callable[[], Awaitable[object]]) -> float:
        gc.collect()
        tracemalloc.start()
        try:
            baseline = tracemalloc.get_traced_memory()[0]
            built = await build()
            gc.collect()
            used = tracemalloc.get_traced_memory()[0] - baseline
        finally:
            tracemalloc.stop()
        del built
        return used / 2**20

    async def plain() -> object:
        return {capability.capability_id: capability for capability in candidates}

    async def registry() -> object:
        built = InMemoryRegistry()
        await built.upsert_many(candidates)
        return built

    return await retained(registry) - await retained(plain)


async def timed_ms(operation: Callable[[], Awaitable[object]], rounds: int = ROUNDS) -> float:
    samples = []
    for _ in range(rounds):
        started = time.perf_counter()
        await operation()
        samples.append(time.perf_counter() - started)
    return median_ms(samples)


async def scale(size: int, servers: int) -> dict[str, float]:
    """Measure `MCPRuntime.retrieve` end to end over `size` capabilities."""
    candidates = catalog(size, servers)
    registry, runtime = scale_runtime(candidates)
    results: dict[str, float] = {}
    prompt = CapabilityType.PROMPT
    async with runtime:
        await register_servers(registry, runtime, candidates, servers)
        everything = RetrieveRequest(query=QUERIES[0], limit=10)
        started = time.perf_counter()
        await runtime.retrieve(everything)
        results["index ms"] = (time.perf_counter() - started) * 1000

        results["list ms"] = await timed_ms(registry.list)
        results["list type ms"] = await timed_ms(
            lambda: registry.list(RegistryListRequest(type=prompt))
        )
        results["list srv+type ms"] = await timed_ms(
            lambda: registry.list(RegistryListRequest(server_id="s0", type=prompt))
        )
        results["query ms"] = await timed_queries(runtime, everything)
        results["1 server ms"] = await timed_queries(
            runtime, RetrieveRequest(query=QUERIES[1], server_id="s0", limit=10)
        )
        results["prompts ms"] = await timed_queries(
            runtime, RetrieveRequest(query=QUERIES[2], type=prompt, limit=10)
        )
        results["srv prompts ms"] = await timed_queries(
            runtime, RetrieveRequest(query=QUERIES[3], server_id="s0", type=prompt, limit=10)
        )

        first = candidates[0]
        await registry.upsert_many(
            [dataclasses.replace(first, description=f"{first.description} Updated.")]
        )
        started = time.perf_counter()
        await runtime.retrieve(everything)
        results["1 changed ms"] = (time.perf_counter() - started) * 1000

        changed = [
            dataclasses.replace(capability, description=f"{capability.description} Revised.")
            for capability in candidates[1::100]
        ]
        await registry.upsert_many(changed)
        started = time.perf_counter()
        await runtime.retrieve(everything)
        results["1% changed ms"] = (time.perf_counter() - started) * 1000

        deleted = [capability.capability_id for capability in candidates[2::100]]
        started = time.perf_counter()
        for capability_id in deleted:
            await registry.remove(capability_id)
        await runtime.retriever.forget(deleted)
        await runtime.retrieve(everything)
        results["1% deleted ms"] = (time.perf_counter() - started) * 1000

        started = time.perf_counter()
        await asyncio.gather(
            *(
                runtime.retrieve(RetrieveRequest(query=QUERIES[i % len(QUERIES)], limit=10))
                for i in range(16)
            )
        )
        results["16 concurrent ms"] = (time.perf_counter() - started) * 1000

        replaced = [
            dataclasses.replace(capability, description=f"{capability.description} Again.")
            for capability in candidates[3::100]
        ]
        started = time.perf_counter()
        await registry.upsert_many(replaced)
        results["upsert 1% ms"] = (time.perf_counter() - started) * 1000
        started = time.perf_counter()
        await registry.remove_server(f"s{servers - 1}")
        results["remove srv ms"] = (time.perf_counter() - started) * 1000
    results["memory MB"] = await memory_mb(size, servers)
    results["indexes MB"] = await secondary_indexes_mb(size, servers)
    return results


async def main() -> None:
    if "--scale" in sys.argv:
        columns = (
            "list ms",
            "list type ms",
            "list srv+type ms",
            "index ms",
            "query ms",
            "1 server ms",
            "prompts ms",
            "srv prompts ms",
            "1 changed ms",
            "1% changed ms",
            "1% deleted ms",
            "16 concurrent ms",
            "upsert 1% ms",
            "remove srv ms",
            "memory MB",
            "indexes MB",
        )
        print(environment())
        for servers in LAYOUTS:
            print(f"\n{servers} server{'s' if servers > 1 else ''}")
            print(f"{'capabilities':>12} " + " ".join(f"{column:>16}" for column in columns))
            for size in SCALE_SIZES:
                results = await scale(size, servers)
                print(
                    f"{size:>12,} " + " ".join(f"{results[column]:>16.3f}" for column in columns),
                    flush=True,
                )
        return
    modes: list[tuple[str, Embedder | None, tuple[int, ...]]] = [
        ("lexical", None, SIZES),
        ("hybrid", HashEmbedder(), SIZES),
    ]
    if (embedder := model_embedder()) is not None:
        modes.append(("model", embedder, MODEL_SIZES))
    print(
        f"{'mode':<8} {'capabilities':>12} {'start ms':>9} {'first query ms':>15} {'median ms':>10}"
    )
    for mode, mode_embedder, sizes in modes:
        for size in sizes:
            startup, indexing, query = await run(mode_embedder, size)
            print(f"{mode:<8} {size:>12,} {startup:>9.0f} {indexing:>15.1f} {query:>10.2f}")


if __name__ == "__main__":
    asyncio.run(main())
