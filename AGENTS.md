# AGENTS.md: ergon

Instructions for AI coding agents working in this repo. Claude Code loads this through
`CLAUDE.md`; other tools read it directly.

ergon starts the tenish suite (cabal and daedalus agents) as one supervised set: as
processes with `ergon up` and `ergon run`, or on Kubernetes with `ergon render` and `ergon apply`.
The README is for a person deciding whether to try it. The detail is in
[docs/reference.md](docs/reference.md) (every command, flag, file and exit code) and
[docs/guide/](docs/guide/README.md). Read the reference before changing a command, and update it
in the same pull request.

## Layout

| Path | What it holds |
|---|---|
| `src/ergon/cli.py` | Every command |
| `src/ergon/suite.py`, `supervisor.py` | Starting and supervising the children |
| `src/ergon/run.py`, `waits.py`, `asks.py`, `plans.py`, `planrun.py`, `ledger_mcp.py` | `ergon run`, plans, the primus and its tool server |
| `src/ergon/k8s*.py` | `ergon render` and `ergon apply` |
| `src/ergon/serve.py`, `workpage.py`, `signin.py`, `cabal_client.py` | `ergon serve`: the MCP server, the Work page and its sign-in |
| `src/ergon/setup.py`, `setup_serve.py` | `ergon setup serve`, bento's setup helper |
| `src/ergon/init.py` | `ergon init` |
| `src/ergon/dispatch.py`, `runner.py` | One way to start any agent: `dispatch.yaml`, the request, the two scripts, the result, and the process that takes a dispatch (`k8s.py` renders it as a container beside daedalus) |
| `src/ergon/nemesis.py`, `nemesis_mcp.py`, `nemesis_dispatch.py` | `ergon nemesis`: security scans, the findings store, Nemesis's tools and her two dispatch scripts |
| `src/ergon/archetypes/` | ergon's own agents: primus, wright, nemesis and the three Fates |
| `src/ergon/sets/` | The packaged set files |
| `image/` | The container image |
| `smoke/` | The suite co-install test |
| `tests/` | Unit tests; `tests/integration/up_smoke.sh` runs `ergon up` end to end |

## Tests

```sh
uv pip install pytest pyyaml joserfc==1.8.0 && uv pip install --no-deps -e . && python -m pytest tests/test_<area>.py
```

Run the tests for the area you changed. CI (`.github/workflows/ergon.yml`) runs the whole suite and
`up_smoke.sh` on every pull request; its `ci` job is the required check.

## Rules

- **This repo is public.** No real host names, addresses, keys, emails or home paths in code,
  docs or tests. `tests/test_archetypes.py` and `tests/test_builtin_fates.py` check the agents.
- **Pins move together.** `pyproject.toml`'s dependencies must match `smoke/requirements.txt`
  exactly; `tests/test_pins.py` fails when they differ.
- **Sign off every commit** with `git commit -s`; the `dco` check fails without it.
- **The README is also the PyPI page.** Links in it are absolute GitHub URLs and images come from
  `raw.githubusercontent.com`, because PyPI doesn't resolve relative paths or draw Mermaid.
- **Keep the README short.** New detail goes in `docs/reference.md` or the guide, and the README
  links to it.
