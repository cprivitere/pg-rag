#!/usr/bin/env python3
"""Install/verify tracked git hooks for this repo (idempotent).

Sets ``core.hooksPath=.githooks`` when missing/mismatched and verifies the
expected hook files exist.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HOOKS_DIR = ROOT / ".githooks"
EXPECTED_HOOKS = ("pre-commit", "commit-msg", "pre-push", "post-merge", "post-rewrite")


def _git(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )


def hooks_path() -> str | None:
    proc = _git("config", "--get", "core.hooksPath")
    if proc.returncode != 0:
        return None
    value = proc.stdout.strip()
    return value or None


def verify() -> list[str]:
    problems: list[str] = []
    if not HOOKS_DIR.is_dir():
        problems.append(f"missing hooks dir: {HOOKS_DIR}")
        return problems
    for name in EXPECTED_HOOKS:
        path = HOOKS_DIR / name
        if not path.is_file():
            problems.append(f"missing hook: .githooks/{name}")
    current = hooks_path()
    if current != ".githooks":
        problems.append(f"core.hooksPath is {current!r} (expected '.githooks')")
    return problems


def install() -> list[str]:
    HOOKS_DIR.mkdir(parents=True, exist_ok=True)
    current = hooks_path()
    if current != ".githooks":
        proc = _git("config", "core.hooksPath", ".githooks")
        if proc.returncode != 0:
            return [f"git config core.hooksPath failed: {proc.stderr.strip()}"]
    return verify()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="verify only; do not write git config")
    args = parser.parse_args(argv)

    problems = verify() if args.check else install()
    if problems:
        for problem in problems:
            print(f"hooks: ERROR {problem}")
        return 1

    mode = "verified" if args.check else "installed"
    print(f"hooks: {mode} (core.hooksPath=.githooks, {len(EXPECTED_HOOKS)} hooks)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
