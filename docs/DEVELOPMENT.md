# Development

## Setup

Python 3.11+. The project uses a project-local venv that is called explicitly, never
activated.

```console
python -m venv .venv
.venv/bin/python -m pip install -e ".[dev]"        # Windows: .venv\Scripts\python.exe
```

## Checks

```console
.venv/bin/python -m ruff check src tests scripts
.venv/bin/python -m ruff format --check src tests scripts
.venv/bin/python -m mypy src
.venv/bin/python -m pytest -m "not live"
```

All four must exit 0 (mypy runs in strict mode). On Windows use `.venv\Scripts\python.exe`.
CI (`.github/workflows/ci.yml`) runs the same four on Ubuntu and Windows for Python 3.11-3.13,
plus a `python -m build` job and the tests without `slow` on the oldest supported Pydantic.

## Layout

- `src/agentreplay/` - the package (see [ARCHITECTURE.md](ARCHITECTURE.md))
- `tests/unit`, `tests/integration` (subprocess and end-to-end tests), `tests/regression`
- `examples/toy_agent/` - scripted agent used by the walkthrough in `examples/README.md`
- `docs/` - architecture, design decisions, limitations

## Testing rules

Deterministic tests only: no sleeps for synchronisation, no network, always `tmp_path`.
Markers `live` (external resources, excluded from the gate) and `slow` are registered and
`--strict-markers` is on. `filterwarnings = error`: a new warning fails the suite.

Two tests execute documentation so it cannot rot: `tests/integration/test_walkthrough.py`
(examples/README.md) and `tests/integration/test_readme_quickstart.py` (README quickstart).

## Packaging

```console
.venv/bin/python -m build      # wheel and sdist into dist/
```

## Coverage

Measured at the v0.1.0 release candidate with
`.venv/bin/python -m pytest -m "not live" --cov=agentreplay --cov-branch --cov-report=term-missing`
(320 tests, Python 3.14, Linux): **96% combined line+branch coverage** (1584 statements, 426
branches). Per module: analyze, errors, redact 100%; canonical, compare, models 99%; cli 96%;
session 96%; replayer 95%; store 93%; recorder 92%; timeline 91%; verifier 91%; `__main__` 0%
(three-line `python -m` shim, not exercised). All core modules are above the 85% target. The
uncovered lines are mostly defensive OS-error paths in `store.py` and rare error branches in
`recorder.py`/`verifier.py`. Coverage is not a proof of correctness; it only shows what the
tests execute.
