"""A scripted (no LLM) "coding agent" used to demonstrate AgentReplay.

Usage: python agent.py --version v1|v2 --workdir PATH

The agent fixes a bug in the sample repo using three tools: read_file, write_file and
run_tests. It is wired for AgentReplay through ``agentreplay.session()``, so the same
script records, replays or runs untouched depending on AGENTREPLAY_MODE.

Paths are relative to ``--workdir`` (the process changes into it) so that recorded call
identities do not depend on where the temp directory happens to be.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import agentreplay
from agentreplay.errors import ReplayMismatchError


def read_file(path: str) -> str:
    return Path(path).read_text(encoding="utf-8")


def write_file(path: str, content: str) -> int:
    return Path(path).write_text(content, encoding="utf-8")


def run_tests() -> dict[str, object]:
    proc = subprocess.run(
        [sys.executable, "-m", "unittest"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    return {"returncode": proc.returncode, "passed": proc.returncode == 0}


FIX_V1 = '"""Tiny calculator."""\n\n\ndef add(a, b):\n    return a + b\n'
FIX_V2 = '"""Tiny calculator (fixed)."""\n\n\ndef add(a, b):\n    """Return the sum."""\n    return a + b\n'


def _verdict(result: dict[str, object]) -> str:
    return "pass" if result["passed"] else "fail"


def run_agent(version: str, ar: Any) -> bool:
    """Run the scripted agent; returns True when the tests pass at the end."""
    read = ar.wrap(read_file, tool="fs", operation="read")
    write = ar.wrap(write_file, tool="fs", operation="write")
    tests = ar.wrap(run_tests, tool="shell", operation="tests")

    if version == "v2":
        read("README.md")  # v2 looks at the README first
    source = read("calc.py")
    read("test_calc.py")
    before = tests()
    print("tests before fix:", _verdict(before))
    if not before["passed"] and "a - b" in source:
        write("calc.py", FIX_V1 if version == "v1" else FIX_V2)
    after = tests()
    print("tests after fix:", _verdict(after))
    return bool(after["passed"])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", choices=["v1", "v2"], required=True)
    parser.add_argument("--workdir", type=Path, required=True)
    args = parser.parse_args(argv)
    os.chdir(args.workdir)
    try:
        with agentreplay.session() as ar:
            ok = run_agent(args.version, ar)
    except ReplayMismatchError as exc:
        print(f"REPLAY MISMATCH: {exc}", file=sys.stderr)
        return 4
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
