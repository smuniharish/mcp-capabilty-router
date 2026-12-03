# Benchmarks

The benchmarks measure the router's own overhead with in-memory adapters, so the
numbers exclude network and server time. They are not part of the test suite.

```bash
uv run python benchmarks/bench_retrieval.py   # start, indexing, and query latency of LoomRetriever
uv run python benchmarks/bench_retrieval.py --scale   # MCPRuntime.retrieve over 1k to 100k capabilities
uv run python benchmarks/bench_runtime.py     # refresh and execute dispatch
```

`bench_retrieval.py` ranks synthetic tool catalogs of 100 to 10,000 capabilities
in the lexical (BM25) and hybrid modes. It reports the RetrievalLoom engine's cold
start, the first query, which indexes the catalog, and the median latency of the
queries that follow. The hybrid mode uses a hash function instead of a model, so it
measures the retriever, not the embedding model. Set
`MCP_ROUTER_EXAMPLE_EMBEDDINGS`, as for the examples, such as
`sentence-transformers:models/bge-m3` with the `models` dependency group, to add a
mode with a real embedding model on catalogs of 100 and 1,000 capabilities.

`--scale` registers 50 servers that share 1,000 to 100,000 capabilities, one in
ten a prompt, and runs `MCPRuntime.retrieve` end to end. It prints the environment,
then reports the time to list the registry, the first query (which indexes the
catalog), the median query over the whole catalog, over one server and over the
prompts only, the query after one capability changed, after 1% changed and after
1% were deleted, 16 concurrent queries, and the memory that the registry and the
index retain. Memory is measured in a separate run, because tracing every
allocation slows indexing severalfold. One run with Python 3.14.4 on Windows 11
(AMD64, 20 logical CPUs), mcp-capability-router 3.0.0 and RetrievalLoom 1.0.0:

| Capabilities | List | Index | Query | One server | Prompts | 1 changed | 1% changed | 1% deleted | 16 concurrent | Memory |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1,000 | 0.0 ms | 1.9 s | 17 ms | 7 ms | 10 ms | 63 ms | 69 ms | 56 ms | 239 ms | 5 MB |
| 10,000 | 0.0 ms | 8.9 s | 20 ms | 18 ms | 20 ms | 88 ms | 187 ms | 112 ms | 325 ms | 32 MB |
| 50,000 | 0.3 ms | 43 s | 46 ms | 50 ms | 53 ms | 121 ms | 518 ms | 311 ms | 887 ms | 159 MB |
| 100,000 | 1.6 ms | 92 s | 99 ms | 69 ms | 87 ms | 207 ms | 1.2 s | 1.2 s | 1.5 s | 332 MB |

Indexing is a one-time cost per capability of under 1 ms, which grows linearly with
the catalog; later refreshes index only what changed. RetrievalLoom writes each
batch of documents in a few statements, so the cost is Python work per document
(validating, hashing and serializing its versions, lineage and index coverage),
not database round trips. Queries scoped to a server or a capability type list only
that slice of the registry, and the retriever skips reconciling the whole index when
every candidate is already indexed. Scoped queries still cost more than their share
of the catalog, because RetrievalLoom evaluates the filter for every posting that
matches the query terms.

`bench_runtime.py` refreshes a server with 1,000 and 10,000 tools twice (the
second refresh finds nothing changed) and reports the median latency of
`MCPRuntime.execute` through the whole resilience pipeline.