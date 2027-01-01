# Security policy

AgentReplay is alpha (0.2.x) software. No security guarantees are made yet, but reports are
welcome.

## Reporting a vulnerability

Please do not open a public issue for a vulnerability. Contact the maintainer privately
(the author listed in `pyproject.toml`) with a description and a reproduction. Expect an
acknowledgement on a best-effort basis.

## Security-relevant behaviour

- **Redaction** removes secrets matching configured key names and common secret formats
  before anything is hashed or written. It cannot detect secrets in unknown formats; see
  [docs/LIMITATIONS.md](docs/LIMITATIONS.md). Treat session directories as sensitive anyway.
- **Hash chain** makes partial edits to a session log detectable. It is not a signature: a
  party able to rewrite the entire file can recompute the chain.
- **Session logs are untrusted input on read.** The reader validates schema and chain, and
  replay only uses an exception type whose module is already loaded, so a tampered log
  cannot trigger arbitrary imports. Replay returns recorded data and never calls the real
  tool.
- Session ids are restricted to a safe character set because they become directory names.
