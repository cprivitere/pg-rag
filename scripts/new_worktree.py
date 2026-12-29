#!/usr/bin/env python3
"""Create or remove a sibling git worktree for a ticket/branch and sync dependencies.

Creates ``../.herdr/worktrees/<repo>/<slug>`` (or an explicit --path), checks out a
new branch from --base (default: origin/main), runs ``uv sync``, and prints the
cut baseline commit. Mirrors the glogger worktree layout. ``--remove <name>``
reverses it after the ticket PR merges: removes the worktree and deletes the
branch (a branch already merged into origin/main is deleted even when the
shared checkout's HEAD trails).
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


def _resolve_path(name: str, path: Path | None) -> Path:
    target = path if path else default_path(name)
    if not target.is_absolute():
        target = ROOT / target
    # Resolve unconditionally: registered-worktree comparison and the CLI
    # `--path` given with `..`/symlinks must name the same file.
    return target.resolve()


def remove(name: str, branch: str | None = None, path: Path | None = None) -> int:
    """Remove the worktree for ``name`` and delete its branch.

    The branch is read from the worktree's own porcelain stanza (``--branch``
    was a custom name, or ``name`` contains ``/`` that ``default_path``
    slugified), never guessed from ``name``: guessing would leave the real
    branch behind and could delete an unrelated same-named branch."""
    target = _resolve_path(name, path)
    listed = _git("worktree", "list", "--porcelain")
    if listed.returncode != 0:
        sys.stderr.write(listed.stdout + listed.stderr)
        return listed.returncode
    registered = False
    registered_branch: str | None = None
    in_block = False
    for line in listed.stdout.splitlines():
        if not line.strip():
            in_block = False
        elif line.startswith("worktree "):
            in_block = Path(line[len("worktree ") :]).resolve() == target
            registered = registered or in_block
        elif in_block and line.startswith("branch refs/heads/"):
            registered_branch = line[len("branch refs/heads/") :]
    if registered:
        removed = _git("worktree", "remove", str(target))
        if removed.returncode != 0:
            sys.stderr.write(removed.stdout + removed.stderr)
            return removed.returncode
        print(f"worktree: {target} removed")
    elif target.exists():
        sys.stderr.write(f"not a registered worktree: {target}\n")
        return 1
    else:
        print(f"worktree: {target} (already gone)")

    # The worktree's own recorded branch wins (an explicit --branch must not
    # redirect the delete at an unrelated branch); only an already-gone
    # worktree falls back to --branch / the name. A registered detached-HEAD
    # worktree has no branch to delete.
    branch = registered_branch if registered else (branch or name)
    if branch is None:
        print("branch:   (detached HEAD; no branch deleted)")
        return 0
    if _git("rev-parse", "--verify", "--quiet", f"refs/heads/{branch}").returncode != 0:
        print(f"branch:   {branch} (not present)")
        return 0
    # `git branch -d` compares only against HEAD, which lags on the shared
    # checkout; a branch that is an ancestor of origin/main is safe to force.
    merged = _git("merge-base", "--is-ancestor", branch, "origin/main").returncode == 0
    deleted = _git("branch", "-D" if merged else "-d", branch)
    if deleted.returncode != 0:
        sys.stderr.write(deleted.stdout + deleted.stderr)
        print(f"branch:   {branch} left in place (not merged into origin/main)")
        return 0
    print(f"branch:   {branch} deleted")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("name", help="Short name (used for sibling dir and default branch)")
    parser.add_argument("--branch", help="Branch name (default: <name>)")
    parser.add_argument("--base", default="origin/main", help="Base ref (default: origin/main)")
    parser.add_argument(
        "--path", type=Path, help="Worktree path (default: sibling ../<repo>-<name>)"
    )
    parser.add_argument("--no-sync", action="store_true", help="Skip uv sync")
    parser.add_argument(
        "--remove",
        action="store_true",
        help="Remove the named worktree and delete its branch (post-merge cleanup)",
    )
    args = parser.parse_args(argv)

    if args.remove:
        return remove(args.name, args.branch, args.path)

    branch = args.branch or args.name
    path = _resolve_path(args.name, args.path)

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
