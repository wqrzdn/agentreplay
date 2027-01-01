# Contributing

Thanks for helping. AgentReplay values correctness and reproducibility over feature count.

1. Set up and run the checks as described in [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md);
   all of them must pass before you open a pull request.
2. Add tests with every change. For bug-prone logic (matching, hashing, parsing) write the
   failing test first. Tests must be deterministic: no sleeps, no network, use `tmp_path`.
3. Do not weaken tests, lint or type settings to get green. If a test is wrong, fix it and
   say why in the pull request.
4. Keep the core guarantees: replay must never silently substitute
   the wrong response, redaction happens before hashing and writing, events are hash-chained
   and the reader tolerates only a truncated final line.
5. Record non-obvious choices in `docs/DESIGN_DECISIONS.md`, user-visible changes in
   `CHANGELOG.md`, and keep README and LIMITATIONS honest: document only what exists.
6. New runtime dependencies need a justification in `DESIGN_DECISIONS.md`.

Style: ruff (line length 100), `mypy --strict`, type hints everywhere, UTF-8 explicit in file
I/O, `pathlib`, cross-platform code (Windows and POSIX).

By contributing you agree your work is released under the MIT license.
