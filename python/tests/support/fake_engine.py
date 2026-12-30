"""Test helper: turn :mod:`tests.support.fake_go_engine` into an executable binary path.

The driver talks to a real subprocess, so the fake must *be* one. This writes a POSIX shell
wrapper that exports the emulator's knobs and execs it with the interpreter running pytest.
"""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
EMULATOR = HERE / "fake_go_engine.py"


def write_fake_binary(
    directory: str | os.PathLike[str],
    *,
    mode: str = "ok",
    count: int = 3,
    step: float = 0.01,
    env: dict[str, str] | None = None,
    name: str = "google-maps-scraper",
) -> str:
    """Create an executable that behaves like the Go engine for one test scenario."""
    target = Path(directory) / name
    target.parent.mkdir(parents=True, exist_ok=True)
    exports = {
        "FAKE_GO_ENGINE_MODE": mode,
        "FAKE_GO_ENGINE_COUNT": str(count),
        "FAKE_GO_ENGINE_STEP": str(step),
        **(env or {}),
    }
    lines = ["#!/bin/sh"]
    lines += [f'export {key}="{value}"' for key, value in exports.items()]
    lines.append(f'exec {sys.executable!r} {str(EMULATOR)!r} "$@"')
    lines.append("")
    target.write_text("\n".join(lines), encoding="utf-8")
    target.chmod(target.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    return str(target)
