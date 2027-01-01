"""The README quickstart is extracted from README.md and executed, so it cannot rot."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

README = Path(__file__).resolve().parents[2] / "README.md"


def _quickstart() -> str:
    text = README.read_text(encoding="utf-8")
    match = re.search(r"Save as `demo.py`:\n\n```python\n(.*?)```", text, re.DOTALL)
    assert match, "README quickstart block not found"
    return match.group(1)


def _run(
    script: Path, cwd: Path, mode: str | None, extra: list[str] | None = None
) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("AGENTREPLAY_")}
    env["AGENTREPLAY_DIR"] = str(cwd / "sessions")
    if mode:
        env["AGENTREPLAY_MODE"] = mode
        env["AGENTREPLAY_SESSION"] = "demo"
    cmd = [sys.executable, *(extra or [str(script)])]
    return subprocess.run(
        cmd, cwd=cwd, env=env, capture_output=True, text=True, encoding="utf-8", check=False
    )


def test_quickstart_record_verify_inspect_replay(tmp_path: Path) -> None:
    script = tmp_path / "demo.py"
    script.write_text(_quickstart(), encoding="utf-8")

    rec = _run(script, tmp_path, "record")
    assert rec.returncode == 0, rec.stderr
    assert rec.stdout.splitlines() == ["really adding", "5"]

    for command in ("verify", "inspect"):
        out = _run(script, tmp_path, None, ["-m", "agentreplay", command, "demo"])
        assert out.returncode == 0, out.stderr
    assert "math.add" in out.stdout

    rep = _run(script, tmp_path, "replay")
    assert rep.returncode == 0, rep.stderr
    assert rep.stdout.splitlines() == ["5"]  # the real function (and its print) never ran

    off = _run(script, tmp_path, None)
    assert off.stdout.splitlines() == ["really adding", "5"]
