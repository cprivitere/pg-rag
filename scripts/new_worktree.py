#!/usr/bin/env python3
"""Create a sibling git worktree for a ticket/branch and sync dependencies.

Creates ``../.herdr/worktrees/<repo>/<slug>`` (or an explicit --path), checks out a
new branch from --base (default: origin/main), runs ``uv sync``, and prints the
cut baseline commit. Mirrors the glogger worktree layout.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _run(cmd: list[str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, check=False)


def _git(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return _run(["git", *args], cwd=cwd or ROOT)


def default_path(name: str) -> Path:
    slug = name.replace("/", "-").replace("\\", "-").strip()
    # Sibling-of-repo-root layout, mirroring glogger: never inside the repo
    # tree (nested worktrees confuse tooling and pollute status).
    return ROOT.parent / ".herdr" / "worktrees" / ROOT.name / slug


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("name", help="Short name (used for sibling dir and default branch)")
    parser.add_argument("--branch", help="Branch name (default: <name>)")
    parser.add_argument("--base", default="origin/main", help="Base ref (default: origin/main)")
    parser.add_argument(
        "--path", type=Path, help="Worktree path (default: sibling ../<repo>-<name>)"
    )
    parser.add_argument("--no-sync", action="store_true", help="Skip uv sync")
    args = parser.parse_args(argv)

    branch = args.branch or args.name
    path = args.path if args.path else default_path(args.name)
    if not path.is_absolute():
        path = (ROOT / path).resolve()

    base = _git("rev-parse", "--verify", "--short", args.base)
    if base.returncode != 0:
        sys.stderr.write(base.stderr or f"unknown base: {args.base}\n")
        return base.returncode or 1
    baseline = base.stdout.strip()

    add = _git("worktree", "add", str(path), "-b", branch, args.base)
    if add.returncode != 0:
        sys.stderr.write(add.stdout + add.stderr)
        return add.returncode

    if not args.no_sync:
        sync = _run(["uv", "sync"], cwd=path)
        if sync.returncode != 0:
            sys.stderr.write(sync.stdout + sync.stderr)
            return sync.returncode

    print(f"worktree: {path}")
    print(f"branch:   {branch}")
    print(f"base:     {args.base} @ {baseline}")
    print("sync:     " + ("skipped" if args.no_sync else "uv sync ok"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
