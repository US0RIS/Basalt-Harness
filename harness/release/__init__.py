"""Release engineering for Basalt Harness v0.3.0 (SPEC section 21.9).

    python -m harness.release coverage-init | coverage-check | run-suite | validate [--strict] | package | smoke <zip>

Nothing here trusts prose: every gate evaluates raw files (JSON measurements, test logs, file existence, git state).
"""
from __future__ import annotations

import subprocess
from pathlib import Path

RELEASE_VERSION = "0.3.0"
REPORT_DIR = "reports/v030-completion"


def default_root() -> Path:
    return Path(__file__).resolve().parents[2]


def git(root: Path, *args: str, check: bool = False) -> str | None:
    """Run git in root; None when git/the repo is unavailable."""
    try:
        r = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0:
        return None
    return r.stdout


def is_git_repo(root: Path) -> bool:
    return git(root, "rev-parse", "--is-inside-work-tree") is not None


def git_head(root: Path) -> str | None:
    out = git(root, "rev-parse", "HEAD")
    return out.strip() if out else None
