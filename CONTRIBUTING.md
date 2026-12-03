# Contributing

Thank you for helping to improve mcp-capability-router. This guide explains how to set
up a development environment, which checks a change must pass, and how to keep the
documentation, examples, and Agent Skills accurate.

## Development setup

You need Python 3.12 through 3.14 and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/smuniharish/mcp-capabilty-router.git
cd mcp-capabilty-router
uv sync --all-extras --all-groups
```

`uv sync` creates a virtual environment and installs the package in editable mode.
The default `dev` group includes tests, lint, and types. Use `--all-extras --all-groups`
for the LangChain integration, code mode, documentation, examples, telemetry, Redis,
auditing, and packaging checks.

Every extra and dependency group resolves in one lockfile without overriding
upstream metadata. Deep Agents is not a managed integration; the
[dependency audit](DEPENDENCY_AUDIT.md#deep-agents-is-not-a-managed-integration)
explains the upstream conflict that excludes it.

## Project layout

| Path | Contents |
| --- | --- |
| `src/mcp_capability_router/` | The package. Core public names are exported from `mcp_capability_router`; telemetry, contract suites, and framework integrations live in the public `otel`, `testing`, and `integrations.<framework>` modules. Implementation details live in `_internal`. |
| `tests/unit/`, `tests/integration/` | Tests of each module, of real FastMCP servers, and of the examples. |
| `tests/property/` | Property-based and stateful tests written with Hypothesis. |
| `examples/` | Runnable examples, with their expected output in `examples/output/`. |
| `docs/` | The documentation site, built with Zensical. |
| `benchmarks/` | Benchmarks of retrieval, refresh, and execution. |
| `scripts/` | Tooling for examples, documentation, diagrams, and distributions. |
| `mcp-capability-router-skills/` | Integration and extension Agent Skills, templates, and evaluations. |

## Checks

Continuous integration runs the following checks. Run them before opening a pull
request:

```bash
uv run ruff format --check .
uv run ruff check .
uv run pyrefly check
uv run pytest --cov
uv run python scripts/run_examples.py
uv run python scripts/check_docs.py
uv run python scripts/render_diagrams.py --check
uv run zensical build --strict
uv run python scripts/check_site_links.py
```

- Tests treat warnings as errors, including any deprecation that the package, its
  tests, examples, or scripts trigger; the project calls no deprecated API.
  Coverage must stay at 100% of lines and branches. Exclude code from coverage only
  when it cannot run, such as the body of an abstract method.
- The core must work without any extra. The `core` job of continuous integration
  installs only the `test` group with `uv sync --no-default-groups --group test` and
  runs every test except those of the extras; see `.github/workflows/ci.yml`.
- Continuous integration runs the Hypothesis tests with more examples. Use the same
  profile locally with `HYPOTHESIS_PROFILE=ci`.
- Examples that need a model, embeddings, PostgreSQL, Redis, Node.js, or a
  browser run only when their environment variable is set; see [`.env.example`](.env.example). The test suite
  runs the model-based examples with scripted models.
- The `models` dependency group installs sentence-transformers and CPU-only PyTorch
  for the examples, benchmarks, and live tests that use local models. Copy models,
  such as `BAAI/bge-m3` and `BAAI/bge-reranker-v2-m3`, into the ignored `models/`
  directory, and run the live tests with
  `MCP_ROUTER_LIVE_MODELS=models uv run pytest -m live --no-cov`.
- After changing an example, regenerate its expected output with
  `uv run python scripts/run_examples.py --update` and review the difference.
- Code blocks in Markdown must compile and import only public names. Mark a block with
  `<!-- test -->` to run it; a following `text` block holds its exact output.
- `ruff format` also formats the Python blocks in Markdown files. Include example
  files in documentation with the block form of snippets, which ruff leaves untouched:
  a `--8<--` line, the file path, and another `--8<--` line.

Continuous integration also tests Python 3.12 through 3.14 on Linux and Windows,
audits the dependencies, and validates the built distributions:

```bash
uv build
uv run twine check --strict dist/*
uv run python scripts/validate_distribution.py dist --python 3.12 --python 3.14
```

## Making changes

- Add a test for every behavior change, and a regression test for every fix.
- Build on the ecosystem: use FastMCP, RetrievalLoom, refresh-engine, and well-maintained
  PyPI packages instead of reimplementing what they provide.
- Keep the core framework-agnostic and async. Code that imports an agent framework
  belongs in `mcp_capability_router.integrations.<framework>`, behind an extra of the
  same name.
- Define extension points as ABCs, and accept application-owned instances of the
  customizable parts of dependencies, such as FastMCP clients, RetrievalLoom components,
  refresh-engine stores, and purgatory storage.
- Keep the public API typed and documented with Google-style docstrings. New public
  names must be exported from `mcp_capability_router` or its public `otel`, `testing`,
  or `integrations.<framework>` modules and listed in the API reference.
- Preserve the guarantees described in the
  [architecture overview](docs/architecture/overview.md).
- Update the guides, examples, Agent Skills, and `CHANGELOG.md` together with the
  behavior they describe.
- When a change affects performance, run the benchmarks before and after it on the
  same machine and include both results.

## Diagrams

Diagrams are written in Mermaid in `docs/assets/diagrams/*.mmd` and committed as light
and dark PNG images. After editing a diagram, render the images with
[Node.js](https://nodejs.org) installed:

```bash
uv run python scripts/render_diagrams.py
```

Set `MERMAID_BROWSER` to the path of an installed Chromium-based browser to reuse it
instead of downloading one.

## Agent Skills

The integration and extension skills in `mcp-capability-router-skills/skills/` must
describe the current public API. After changing the API or either skill, follow
[the skill validation guide](mcp-capability-router-skills/validation/README.md).

## Releases

Releases are published manually and follow [semantic versioning](https://semver.org/):

1. Set the version in `pyproject.toml` and `metadata.version` in both Agent Skills,
   then run `uv lock`. A test fails until the versions match.
2. Move the changelog entries under a heading with the version.
3. Merge the changes into `master` after continuous integration passes, then tag the
   commit with the version and a `v` prefix, such as `v1.0.1`, and push the tag.
4. Build and check the distributions from a clean checkout of the tag:

   ```bash
   uv build
   uv run twine check --strict dist/*
   uv run python scripts/validate_distribution.py dist --python 3.12 --python 3.14
   ```

   Inspect the wheel and source archive contents before upload:

   ```bash
   python -m zipfile -l dist/mcp_capability_router-<version>-py3-none-any.whl
   tar -tf dist/mcp_capability_router-<version>.tar.gz
   ```

5. Upload them manually with `uv publish`, supplying a PyPI API token through
   `UV_PUBLISH_TOKEN`; never commit the token. CI does not publish packages.
6. Publish a GitHub release manually for the tag with the changelog entries.

The point-in-time dependency review, PyPI versions, selected versions, and sources are
recorded in [DEPENDENCY_AUDIT.md](DEPENDENCY_AUDIT.md).

## License

By contributing, you agree that your contributions are licensed under the
[Apache License 2.0](LICENSE).
