"""Smoke tests: the package imports and the CLI reports its version."""

from __future__ import annotations

import json
import re
import subprocess
import sys

from typer.testing import CliRunner

import agentreplay
from agentreplay.cli import app

# PEP 440 public version, optionally with a .devN / aN / bN / rcN suffix.
_PEP440 = re.compile(r"^\d+\.\d+\.\d+((a|b|rc)\d+)?(\.dev\d+)?$")


def test_version_is_pep440() -> None:
    assert _PEP440.match(agentreplay.__version__), agentreplay.__version__


def test_cli_version_flag_prints_package_version() -> None:
    result = CliRunner().invoke(app, ["--version"])
    assert result.exit_code == 0
    assert result.output.strip() == f"agentreplay {agentreplay.__version__}"


def test_cli_version_command_json() -> None:
    result = CliRunner().invoke(app, ["version", "--json"])
    assert result.exit_code == 0
    assert json.loads(result.output) == {"version": agentreplay.__version__}


def test_python_dash_m_entry_point() -> None:
    proc = subprocess.run(
        [sys.executable, "-m", "agentreplay", "--version"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == f"agentreplay {agentreplay.__version__}"
