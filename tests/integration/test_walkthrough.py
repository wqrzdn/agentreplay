"""The examples/README.md walkthrough, executed end to end in subprocesses."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

EXAMPLE = Path(__file__).resolve().parents[2] / "examples" / "toy_agent"
BUGGY = "return a - b"


def _env(extra: dict[str, str]) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("AGENTREPLAY_")}
    env.update(extra)
    return env


def _agent(
    version: str, workdir: Path, store: Path, mode: str, session: str
) -> subprocess.CompletedProcess[str]:
    env = _env(
        {"AGENTREPLAY_MODE": mode, "AGENTREPLAY_SESSION": session, "AGENTREPLAY_DIR": str(store)}
    )
    return subprocess.run(
        [
            sys.executable,
            str(EXAMPLE / "agent.py"),
            "--version",
            version,
            "--workdir",
            str(workdir),
        ],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


def _cli(*args: str, store: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "agentreplay", *args, "--dir", str(store)],
        env=_env({}),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


def _fresh_repo(dest: Path) -> Path:
    shutil.copytree(EXAMPLE / "sample_repo", dest)
    return dest


def test_full_walkthrough(tmp_path: Path) -> None:
    store = tmp_path / "store"
    repo = _fresh_repo(tmp_path / "repo")
    calc = repo / "calc.py"

    # 1. record v1: the real tools run and fix the bug.
    rec = _agent("v1", repo, store, "record", "v1")
    assert rec.returncode == 0, rec.stderr
    assert rec.stdout.splitlines() == ["tests before fix: fail", "tests after fix: pass"]
    assert BUGGY not in calc.read_text(encoding="utf-8")
    assert _cli("verify", "v1", store=store).returncode == 0

    # 2. replay v1 against a pristine copy: no tool executes, so the bug stays in place.
    shutil.rmtree(repo)
    repo = _fresh_repo(tmp_path / "repo")
    rep = _agent("v1", repo, store, "replay", "v1")
    assert rep.returncode == 0, rep.stderr
    assert rep.stdout == rec.stdout
    assert BUGGY in (repo / "calc.py").read_text(encoding="utf-8"), "write_file ran in replay"

    # 3. strict replay of v1 with the changed agent (v2) fails with a clear mismatch.
    mismatch = _agent("v2", repo, store, "replay", "v1")
    assert mismatch.returncode == 4
    assert "REPLAY MISMATCH" in mismatch.stderr
    assert "README.md" in mismatch.stderr
    assert BUGGY in (repo / "calc.py").read_text(encoding="utf-8")

    # 4. record v2 for real, then compare.
    rec2 = _agent("v2", repo, store, "record", "v2")
    assert rec2.returncode == 0, rec2.stderr
    diff = _cli("compare", "v1", "v2", "--json", store=store)
    assert diff.returncode == 1
    report = json.loads(diff.stdout)
    assert report["identical"] is False
    assert report["first_divergence"] is not None
    text = _cli("compare", "v1", "v2", store=store)
    assert "first divergence: added fs.read" in text.stdout
    assert "changed_input" in text.stdout
    same = _cli("compare", "v1", "v1", store=store)
    assert same.returncode == 0

    # The analyzer sees v1's failing first test run.
    analysis = _cli("analyze", "v1", "--json", store=store)
    assert analysis.returncode == 0, analysis.stderr
