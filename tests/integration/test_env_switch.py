"""The same unmodified script is recorded, then replayed, in subprocesses."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from agentreplay import Recorder, Replayer, session
from agentreplay.errors import ConfigError, ReplayMismatchError
from agentreplay.session import NoOpSession

SCRIPT = """
import sys
from pathlib import Path
import agentreplay

SIDE_EFFECTS = Path(sys.argv[1])

def read_file(path):
    with SIDE_EFFECTS.open("a", encoding="utf-8") as f:
        f.write("read " + path + "\\n")
    return "contents of " + path

with agentreplay.session() as ar:
    read_file = ar.wrap(read_file, tool="fs", operation="read")
    print(read_file("auth.py"))
    print(read_file("config.py"))
"""


def _run(
    script: Path, effects: Path, env_extra: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("AGENTREPLAY_")}
    env.update(env_extra)
    return subprocess.run(
        [sys.executable, str(script), str(effects)],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


def test_record_then_replay_runs_no_real_tool(tmp_path: Path) -> None:
    script = tmp_path / "agent.py"
    script.write_text(SCRIPT, encoding="utf-8")
    effects = tmp_path / "effects.txt"
    store = tmp_path / "store"
    base = {"AGENTREPLAY_SESSION": "s1", "AGENTREPLAY_DIR": str(store)}

    rec = _run(script, effects, {**base, "AGENTREPLAY_MODE": "record"})
    assert rec.returncode == 0, rec.stderr
    assert effects.read_text(encoding="utf-8").splitlines() == ["read auth.py", "read config.py"]

    effects.unlink()
    rep = _run(script, effects, {**base, "AGENTREPLAY_MODE": "replay"})
    assert rep.returncode == 0, rep.stderr
    assert not effects.exists(), "real tool ran during replay"
    assert rep.stdout == rec.stdout


def test_off_runs_tools_for_real_and_writes_nothing(tmp_path: Path) -> None:
    script = tmp_path / "agent.py"
    script.write_text(SCRIPT, encoding="utf-8")
    effects = tmp_path / "effects.txt"
    store = tmp_path / "store"
    out = _run(script, effects, {"AGENTREPLAY_DIR": str(store)})
    assert out.returncode == 0, out.stderr
    assert len(effects.read_text(encoding="utf-8").splitlines()) == 2
    assert not store.exists()


def test_replay_without_session_is_config_error() -> None:
    with pytest.raises(ConfigError, match="AGENTREPLAY_SESSION"):
        session(env={"AGENTREPLAY_MODE": "replay"})


def test_unknown_mode_is_config_error() -> None:
    with pytest.raises(ConfigError, match="recrod"):
        session(env={"AGENTREPLAY_MODE": "recrod"})


def test_mode_dispatch_and_overrides(tmp_path: Path) -> None:
    assert isinstance(session(env={}), NoOpSession)
    assert isinstance(session(env={"AGENTREPLAY_MODE": " OFF "}), NoOpSession)
    rec = session(env={"AGENTREPLAY_MODE": "Record", "AGENTREPLAY_DIR": str(tmp_path)})
    assert isinstance(rec, Recorder)
    with Recorder("x", directory=tmp_path) as r:
        r.wrap(lambda: 1, tool="t", operation="o")()
    rp = session(mode="replay", session_id="x", directory=tmp_path, env={})
    assert isinstance(rp, Replayer)


def test_replay_from_environment_is_strict_about_order(tmp_path: Path) -> None:
    def read(path: str) -> str:
        return "contents of " + path

    env = {"AGENTREPLAY_SESSION": "s1", "AGENTREPLAY_DIR": str(tmp_path)}
    with session(env={**env, "AGENTREPLAY_MODE": "record"}) as rec:
        tool = rec.wrap(read, tool="fs", operation="read")
        tool("auth.py")
        tool("config.py")

    with (
        pytest.raises(ReplayMismatchError, match=r"config\.py"),
        session(env={**env, "AGENTREPLAY_MODE": "replay"}) as rep,
    ):
        rep.wrap(read, tool="fs", operation="read")("config.py")


def test_noop_returns_function_unchanged() -> None:
    def f(a: int) -> int:
        return a

    ns = NoOpSession()
    assert ns.wrap(f, tool="t") is f
    assert ns.tool("t")(f) is f
