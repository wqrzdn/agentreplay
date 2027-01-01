"""Environment-driven mode switch.

``session()`` lets an unmodified agent script be recorded, replayed or left alone::

    with agentreplay.session() as ar:
        read_file = ar.wrap(read_file, tool="fs", operation="read")

Environment variables:

* ``AGENTREPLAY_MODE``: ``record``, ``replay`` or ``off`` (default ``off``; case-insensitive).
* ``AGENTREPLAY_SESSION``: session id. Required for ``replay``; for ``record`` a fresh id
  is generated when unset.
* ``AGENTREPLAY_DIR``: session store directory (default ``.agentreplay``).

An unknown mode is an error rather than a silent fallback to ``off``: a typo must not
quietly disable recording or, worse, run real tools when replay was intended.
Explicit keyword arguments override the environment.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from types import TracebackType
from typing import Any, Self, TypeVar

from agentreplay.errors import ConfigError
from agentreplay.recorder import Recorder
from agentreplay.redact import RedactionPolicy
from agentreplay.replayer import Replayer

__all__ = ["ENV_DIR", "ENV_MODE", "ENV_SESSION", "NoOpSession", "session"]

ENV_MODE = "AGENTREPLAY_MODE"
ENV_SESSION = "AGENTREPLAY_SESSION"
ENV_DIR = "AGENTREPLAY_DIR"
_MODES = ("record", "replay", "off")

F = TypeVar("F", bound=Callable[..., Any])


class NoOpSession:
    """Mode ``off``: same API as Recorder/Replayer, wrapped functions are returned as-is."""

    session_id: str | None = None

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        return None

    def tool(self, tool: str, *, operation: str | None = None) -> Callable[[F], F]:
        """Decorator that returns the function unchanged."""

        def decorate(fn: F) -> F:
            return fn

        return decorate

    def wrap(self, fn: F, *, tool: str, operation: str | None = None) -> F:
        """Return *fn* unchanged."""
        return fn


def session(
    *,
    mode: str | None = None,
    session_id: str | None = None,
    directory: str | os.PathLike[str] | None = None,
    policy: RedactionPolicy | None = None,
    env: Mapping[str, str] | None = None,
) -> Recorder | Replayer | NoOpSession:
    """Return a Recorder, Replayer or no-op according to the environment (see module doc)."""
    environ = os.environ if env is None else env
    raw = mode if mode is not None else environ.get(ENV_MODE, "off")
    chosen = raw.strip().lower() or "off"
    if chosen not in _MODES:
        raise ConfigError(
            f"{ENV_MODE}={raw!r} is not valid; use one of: {', '.join(_MODES)}. "
            "Unset it (or use 'off') to disable AgentReplay."
        )
    if chosen == "off":
        return NoOpSession()
    sid = session_id if session_id is not None else (environ.get(ENV_SESSION) or None)
    where = directory if directory is not None else environ.get(ENV_DIR) or ".agentreplay"
    if chosen == "record":
        return Recorder(sid, directory=where, policy=policy)
    if sid is None:
        raise ConfigError(
            f"{ENV_MODE}=replay needs a session to replay; set {ENV_SESSION} to a recorded id."
        )
    return Replayer(sid, directory=where, policy=policy)
