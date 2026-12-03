# Dependency audit

**Source:** PyPI JSON release metadata (`https://pypi.org/pypi/<package>/json`) and
the official release notes of each package. Only stable, non-yanked releases are
considered. The repository supports Python 3.12–3.14.

Every declared build, core, extra, and dependency-group requirement has the latest
stable PyPI release as its lower bound, and the lock selects that release. The CI
`lowest-direct` job installs exactly these floors and runs the full test suite.

| Class | Package | Requirement floor | Locked | Latest stable | Result |
| --- | --- | ---: | ---: | ---: | --- |
| Build | [uv-build](https://pypi.org/project/uv-build/) | 0.13.12 | 0.13.12 | 0.13.12 | Current |
| Core | [aiolimiter](https://pypi.org/project/aiolimiter/) | 1.3.0 | 1.3.0 | 1.3.0 | Current |
| Core | [anyio](https://pypi.org/project/anyio/) | 4.16.0 | 4.16.0 | 4.16.0 | Current |
| Core, Codemode extra | [fastmcp](https://pypi.org/project/fastmcp/) | 4.2.6 | 4.2.6 | 4.2.6 | Current |
| Core | [httpx2](https://pypi.org/project/httpx2/) | 2.17.0 | 2.17.0 | 2.17.0 | Current |
| Core | [mcp](https://pypi.org/project/mcp/) | 2.3.0 | 2.3.0 | 2.3.0 | Current |
| Core | [opentelemetry-api](https://pypi.org/project/opentelemetry-api/) | 1.45.3 | 1.45.3 | 1.45.3 | Current |
| Core | [pydantic](https://pypi.org/project/pydantic/) | 2.14.4 | 2.14.4 | 2.14.4 | Current |
| Core, Redis extra | [purgatory](https://pypi.org/project/purgatory/) | 3.0.2 | 3.0.2 | 3.0.2 | Current |
| Core, Otel extra | [refresh-engine](https://pypi.org/project/refresh-engine/) | 2.0.0 | 2.0.0 | 2.0.0 | Current |
| Core | [retrievalloom](https://pypi.org/project/retrievalloom/) | 1.0.0 | 1.0.0 | 1.0.0 | Current |
| Core | [tenacity](https://pypi.org/project/tenacity/) | 9.2.1 | 9.2.1 | 9.2.1 | Current |
| Langchain extra | [langchain](https://pypi.org/project/langchain/) | 1.5.2 | 1.5.2 | 1.5.2 | Current |
| Langchain extra | [langchain-core](https://pypi.org/project/langchain-core/) | 1.8.5 | 1.8.5 | 1.8.5 | Current |
| Otel extra, Test group | [opentelemetry-sdk](https://pypi.org/project/opentelemetry-sdk/) | 1.45.3 | 1.45.3 | 1.45.3 | Current |
| Test group | [coverage](https://pypi.org/project/coverage/) | 7.18.0 | 7.18.0 | 7.18.0 | Current |
| Test group | [hypothesis](https://pypi.org/project/hypothesis/) | 6.170.27 | 6.170.27 | 6.170.27 | Current |
| Test group | [pytest](https://pypi.org/project/pytest/) | 9.2.0 | 9.2.0 | 9.2.0 | Current |
| Test group | [pytest-asyncio](https://pypi.org/project/pytest-asyncio/) | 1.5.0 | 1.5.0 | 1.5.0 | Current |
| Test group | [pytest-cov](https://pypi.org/project/pytest-cov/) | 7.1.0 | 7.1.0 | 7.1.0 | Current |
| Test group | [pytest-timeout](https://pypi.org/project/pytest-timeout/) | 2.4.0 | 2.4.0 | 2.4.0 | Current |
| Test group | [skills-ref](https://pypi.org/project/skills-ref/) | 0.1.1 | 0.1.1 | 0.1.1 | Current |
| Lint group | [ruff](https://pypi.org/project/ruff/) | 0.17.6 | 0.17.6 | 0.17.6 | Current |
| Types group | [pyrefly](https://pypi.org/project/pyrefly/) | 1.5.2 | 1.5.2 | 1.5.2 | Current |
| Docs group | [griffe-pydantic](https://pypi.org/project/griffe-pydantic/) | 1.3.2 | 1.3.2 | 1.3.2 | Current |
| Docs group | [mkdocstrings-python](https://pypi.org/project/mkdocstrings-python/) | 2.0.11 | 2.0.11 | 2.0.11 | Current |
| Docs group | [zensical](https://pypi.org/project/zensical/) | 0.1.5 | 0.1.5 | 0.1.5 | Current |
| Examples group | [asyncpg](https://pypi.org/project/asyncpg/) | 0.32.0 | 0.32.0 | 0.32.0 | Current |
| Examples group | [langchain-openai](https://pypi.org/project/langchain-openai/) | 1.8.5 | 1.8.5 | 1.8.5 | Current |
| Examples group | [langgraph](https://pypi.org/project/langgraph/) | 1.2.25 | 1.2.25 | 1.2.25 | Current |
| Examples group | [langgraph-swarm](https://pypi.org/project/langgraph-swarm/) | 0.1.0 | 0.1.0 | 0.1.0 | Current |
| Examples group | [openai](https://pypi.org/project/openai/) | 3.63.0 | 3.63.0 | 3.63.0 | Current |
| Examples group | [opentelemetry-exporter-otlp-proto-grpc](https://pypi.org/project/opentelemetry-exporter-otlp-proto-grpc/) | 1.45.3 | 1.45.3 | 1.45.3 | Current |
| Examples group | [prometheus-client](https://pypi.org/project/prometheus-client/) | 0.26.0 | 0.26.0 | 0.26.0 | Current |
| Package group | [twine](https://pypi.org/project/twine/) | 7.0.0 | 7.0.0 | 7.0.0 | Current |
| Audit group | [pip-audit](https://pypi.org/project/pip-audit/) | 2.10.1 | 2.10.1 | 2.10.1 | Current |
| Models group | [sentence-transformers](https://pypi.org/project/sentence-transformers/) | 6.3.0 | 6.3.0 | 6.3.0 | Current |
| Models group | [torch](https://pypi.org/project/torch/) | 2.15.0 | 2.15.0+cpu | 2.15.0 | Current† |

† The `models` group uses the official PyTorch CPU wheel index. `2.15.0+cpu` is
the CPU build of PyPI's `2.15.0` release. The security workflow removes the local
`+cpu` suffix when submitting that locked version to pip-audit, which looks up
advisories against PyPI.

### Known development dependency conflict

`google-genai` 3.7.0, the latest release, requires `tenacity>=8.2.3,<9.2.0`, while
the core dependencies `refresh-engine` 2.0.0 and this package (whose
`resilience` module imports `tenacity`) require `tenacity>=9.2.1`. Deep Agents
0.7.44 requires `langchain-google-genai>=4.4.3,<5`, and `langchain-google-genai`
4.5.4 requires `google-genai>=3.3.0`. With current stable metadata, these
requirements cannot be satisfied together. The project does not override
dependency metadata: Deep Agents is excluded from the managed dependency groups
and lockfile until the upstream requirements permit a valid resolution. Its
example and integration instructions have been removed rather than keeping an
uninstallable path in the repository. The other core, extra, and development
groups resolve without this conflict.

`pip-audit --strict --disable-pip --no-deps` found no known vulnerabilities in
the exported runtime requirements or in the managed development requirements.
The core environment and each extra (`langchain`, `codemode`, `otel`, `redis`,
`all`) pass `uv pip check` when synchronized independently. The all-groups
environment is also checked after removing the conflicting, unmanaged
Deep-Agents dependency.

### Compatibility review

- **FastMCP 4.2.6, mcp 2.3.0:** the router uses the FastMCP client, its transforms,
  server, and code mode, and the MCP SDK's OpenTelemetry spans; the full suite, the
  examples, and a live OTLP export to Jaeger pass.
- **refresh-engine 2.0.0 and RetrievalLoom 1.0.0:** the runtime passes their
  configuration objects through `RuntimeConfig` and `LoomRetrieverConfig`; the
  Redis, PostgreSQL, and Qdrant examples pass against live services.
- **LangChain 1.5, LangGraph 1.2.25, OpenAI 3.63.0:** the managed agent examples
  pass against an OpenAI-compatible endpoint.
- **Zensical 0.1.5, mkdocstrings-python 2.0.11, griffe-pydantic 1.3.2:** the strict
  documentation build and link validation pass.
