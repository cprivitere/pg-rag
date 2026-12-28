#!/usr/bin/env python3
"""Lint changed hand-maintained Markdown files with markdownlint-cli2.

Scope: every changed `*.md` file (except deletions) in the selected diff.

Grandfathering: only changed files are linted; pre-existing findings in
untouched files stay out of scope. CI passes `--base <sha>` (PR base or
push `before`; an all-zero sha falls back to `HEAD~1`). A local run with
no `--base` lints staged + unstaged files PLUS files changed in unpushed
commits (base via unpushed_base(); when neither ref resolves, worktree
files only). Untracked files are out of scope. `--push` (the pre-push
hook) lints ONLY unpushed-commit files, and fails closed listing any file
that also has uncommitted worktree changes — the linter reads the
worktree, so checking those files would mask the committed content
actually being pushed.

The linter command defaults to `markdownlint-cli2` from PATH; override
with `MARKDOWNLINT`. The config is `.markdownlint.jsonc`.
"""

from __future__ import annotations

import argparse
import os
import shlex
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def in_scope(path: str) -> bool:
    """True for markdown files this gate owns."""
    return path.endswith(".md")


def git(*args: str) -> list[str]:
    """NUL-delimited git output, decoded per path (no core.quotePath mangling)."""
    # -z: NUL-delimited output; git quotes non-ASCII paths by default.
    # text=False: split raw bytes on NUL, decode per path with surrogateescape
    # so undecodable bytes survive as names.
    out = subprocess.run(
        ["git", *args, "-z"],
        capture_output=True,
        check=True,
    ).stdout
    return [p.decode("utf-8", "surrogateescape") for p in out.split(b"\0") if p]


def unpushed_base() -> str | None:
    """Fork point of HEAD vs the remote, for linting unpushed commits.

    Tries the upstream first (`@{u}`), then the remote default
    (`origin/HEAD`, which covers `git push -u` on a fresh branch with no
    upstream yet). Returns None when neither ref resolves.
    """
    for base_ref in ("@{u}", "origin/HEAD"):
        try:
            base = subprocess.run(
                ["git", "merge-base", "HEAD", base_ref],
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
        except subprocess.CalledProcessError:
            continue
        if base:
            return base
    return None


def main(argv: list[str] | None = None) -> int:
    """Lint hand-maintained Markdown changed by the selected scope.

    `--base <sha>` (CI): files changed between base and HEAD. `--push`
    (pre-push hook): files changed in unpushed commits only, failing
    closed on worktree overlap. Neither flag (commit hook / manual):
    worktree files plus unpushed commits. Returns the linter exit code,
    1 on overlap or gate failure, 0 when nothing in scope.
    """
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default=None)
    parser.add_argument(
        "--push",
        action="store_true",
        help="lint only unpushed-commit files; fail if any has "
        "uncommitted worktree changes (worktree content would mask "
        "the committed content being pushed)",
    )
    args = parser.parse_args(argv)

    # Every path below (git output, file checks, linter args) is repo-root
    # relative: anchor once so a call from another cwd cannot silently
    # narrow the scope to zero files and pass green.
    os.chdir(ROOT)

    if args.push:
        base = unpushed_base()
        if base is None:
            print(
                "Cannot determine pushed range: no upstream and no "
                "origin/HEAD. Push once with -u, then push again.",
                file=sys.stderr,
            )
            return 1
        files = git("diff", "--name-only", base, "HEAD")
        # Worktree content masks committed content for these files: the
        # linter reads the worktree, but the push ships HEAD. Fail closed
        # with an actionable message instead of checking the wrong bytes.
        # (The commit hook never runs --push, so amend/refine flows that
        # legitimately stack worktree tweaks on unpushed commits are
        # unaffected.)
        masked = sorted(
            f
            for f in set(files) & set(git("diff", "--name-only", "--no-renames", "HEAD"))
            if in_scope(f)
        )
        if masked:
            print(
                "Refusing to lint pushed Markdown with uncommitted changes "
                "(worktree content would mask the committed content):",
                file=sys.stderr,
            )
            for f in masked:
                print(f"  {f}", file=sys.stderr)
            print(
                "Commit (or stash) these files first, then push again.",
                file=sys.stderr,
            )
            return 1
    elif args.base is None:
        files = git("diff", "--name-only", "HEAD")
        # Unpushed commits: invisible to the worktree diff above, but
        # exactly what the pre-push hook must check on a clean tree.
        base = unpushed_base()
        if base is not None:
            files += git("diff", "--name-only", base, "HEAD")
    else:
        base = args.base
        if base.strip("0") == "":
            print(
                "zero base sha (manual dispatch); falling back to HEAD~1",
                file=sys.stderr,
            )
            base = "HEAD~1"
        files = git("diff", "--name-only", base, "HEAD")

    files = [f for f in files if in_scope(f) and os.path.isfile(f)]
    if not files:
        print("No changed hand-maintained markdown files.")
        return 0

    cmd = shlex.split(
        os.environ.get("MARKDOWNLINT", "markdownlint-cli2"),
        posix=os.name != "nt",
    )
    # ":" prefix: markdownlint-cli2 literal-path mode; without it args are
    # globs and a file like docs/notes[1].md can skip or match elsewhere.
    cmd += ["--config", ".markdownlint.jsonc"] + [f":{f}" for f in files]
    print("+", " ".join(cmd))
    return subprocess.run(cmd, check=False).returncode


if __name__ == "__main__":
    sys.exit(main())
