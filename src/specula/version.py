from __future__ import annotations

import os
import subprocess
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path


def agent_version() -> str:
    try:
        return version("specula")
    except PackageNotFoundError:
        return "1.0.0"


def agent_commit() -> str:
    """Коммит агента: git describe репозитория, где лежит код, иначе SPECULA_COMMIT (Docker)."""
    env = os.getenv("SPECULA_COMMIT")
    root = Path(__file__).resolve().parents[2]
    try:
        out = subprocess.run(
            ["git", "-C", str(root), "describe", "--tags", "--always", "--dirty"],
            capture_output=True, text=True, timeout=5,
        )
        if out.returncode == 0 and out.stdout.strip():
            return out.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return env or "нет git-метаданных"
