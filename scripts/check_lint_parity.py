#!/usr/bin/env python3
"""Gate: lint-slice parity between the places that name checks.

`mise.toml` owns the check list — internal `mise run` refs in
`mise.toml` / `.github/workflows/ci.yml`, and `AGENTS.md` Linting-section
mentions of `lint:*` tasks must resolve to tasks mise defines.

`--push` (pre-push hook): fail closed listing any guarded source file
that differs between worktree and HEAD before checking anything — the
checks read worktree bytes but certify the pushed revision, so divergent
inputs would mask the committed content.

Ported from glogger's `check-lint-parity.py`, adapted to pg-rag (no
`.pre-commit-config.yaml`, no TODO location contract, CI is
`.github/workflows/ci.yml` and runs direct commands rather than
`mise run` slices).

Stderr/stdout discipline: each stage fails LOUD (exit 2) on tool
error, reports a finding (exit 1 via fail=1) on drift, passes silent on
no drift — a broken search never reads as a pass.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

PUSH_GUARD_FILES = [
    "AGENTS.md",
    "mise.toml",
    ".github/workflows/ci.yml",
    ".githooks/pre-push",
    ".markdownlint.jsonc",
    ".yamllint",
    "ruff.toml",
    "docs/TEST_CONTRACTS.md",
    "scripts/check_docs.py",
    "scripts/check_lint_parity.py",
    "scripts/lint_markdown_changed.py",
    "scripts/check_exec_bit.py",
    "scripts/check_commit_msg.py",
]

# Slices that must never sit in lint:fast (commit stage stays seconds-scale).
HEAVY_SLICES = (
    "lint",
    "lint:full",
    "lint-all",
    "lint:markdown-push",
    "lint:parity-push",
    "test",
)

# Required task names (the ticket contract).
REQUIRED_TASKS = (
    "lint:fast",
    "lint",
    "lint:full",
    "lint-all",
    "test",
)

# Every one of these command tokens must appear in .github/workflows/ci.yml.
CI_REQUIRED_TOKENS = (
    "ruff check src scripts tests",
    "ruff format --check src scripts tests",
    "scripts/check_docs.py",
    "scripts/check_constraints.py",
    "yamllint .github",
    "shellcheck .githooks/",
    "scripts/lint_markdown_changed.py",
    "scripts/check_lint_parity.py",
)

PRE_COMMIT_REF_RE = re.compile(r"mise run ([a-z0-9:._-]+)")
LINT_MENTION_RE = re.compile(r"(?<![A-Za-z0-9_-])lint:[a-z0-9-]+")
FAST_TASK_RE = re.compile(r"""['"]([a-z0-9:._-]+)['"]""")


def die(msg: str) -> int:
    print(f"lint-parity: {msg}", file=sys.stderr)
    return 2


def run_git(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


def push_guard() -> int:
    proc = run_git("diff", "--name-only", "HEAD", "--", *PUSH_GUARD_FILES)
    if proc.returncode != 0:
        return die(f"git diff failed: {proc.stderr.strip()}")
    diverged = proc.stdout.strip()
    if diverged:
        print(
            "lint-parity: refusing to certify pushed config with uncommitted "
            "changes (worktree bytes would mask the committed revision):",
            file=sys.stderr,
        )
        for line in diverged.splitlines():
            print(f"  {line}", file=sys.stderr)
        print("Commit (or stash) these files first, then push again.", file=sys.stderr)
        return 1
    return 0


def mise_tasks() -> set[str] | None:
    try:
        proc = subprocess.run(
            ["mise", "tasks", "--name-only"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
    except FileNotFoundError:
        print("lint-parity: mise tasks --name-only failed", file=sys.stderr)
        return None
    if proc.returncode != 0:
        print("lint-parity: mise tasks --name-only failed", file=sys.stderr)
        return None
    tasks = {line.strip() for line in proc.stdout.splitlines() if line.strip()}
    if not tasks:
        print("lint-parity: empty mise task list", file=sys.stderr)
        return None
    return tasks


def linting_section(text: str) -> str:
    lines = text.splitlines()
    in_section = False
    kept: list[str] = []
    for line in lines:
        if line.startswith("## Linting"):
            in_section = True
            continue
        if in_section and line.startswith("## "):
            break
        if in_section:
            kept.append(line)
    return "\n".join(kept)


def check_required_tasks(tasks: set[str]) -> int:
    fail = 0
    for name in REQUIRED_TASKS:
        if name not in tasks:
            print(f"lint-parity: required task '{name}' missing from mise.toml")
            fail = 1
    return fail


def check_agents_mentions(tasks: set[str]) -> int:
    fail = 0
    path = ROOT / "AGENTS.md"
    if not path.is_file():
        print("lint-parity: cannot read AGENTS.md", file=sys.stderr)
        return 2
    section = linting_section(path.read_text(encoding="utf-8"))
    for mention in LINT_MENTION_RE.findall(section):
        if mention not in tasks:
            print(f"lint-parity: AGENTS.md names '{mention}', not defined in mise.toml")
            fail = 1
    for ref in PRE_COMMIT_REF_RE.findall(section):
        if ref not in tasks:
            print(f"lint-parity: AGENTS.md calls 'mise run {ref}', not defined in mise.toml")
            fail = 1
    return fail


def check_internal_refs(tasks: set[str]) -> int:
    """`mise run` refs inside mise.toml and ci.yml must resolve too."""
    fail = 0
    for rel in ("mise.toml", ".github/workflows/ci.yml"):
        path = ROOT / rel
        if not path.is_file():
            continue
        for ref in PRE_COMMIT_REF_RE.findall(path.read_text(encoding="utf-8")):
            if ref.endswith(":"):
                continue
            if ref not in tasks:
                print(f"lint-parity: {rel} calls 'mise run {ref}', not defined in mise.toml")
                fail = 1
    return fail


def fast_stanza_body() -> str | None:
    path = ROOT / "mise.toml"
    if not path.is_file():
        print("lint-parity: cannot read mise.toml", file=sys.stderr)
        return None
    in_fast = False
    body: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip() == '[tasks."lint:fast"]':
            in_fast = True
            continue
        if in_fast and line.startswith("["):
            break
        if in_fast:
            body.append(line)
    text = "\n".join(body).strip()
    if not text:
        print("lint-parity: lint:fast stanza missing or empty in mise.toml", file=sys.stderr)
        return None
    return text


def task_stanza_body(task_name: str) -> str | None:
    path = ROOT / "mise.toml"
    if not path.is_file():
        print("lint-parity: cannot read mise.toml", file=sys.stderr)
        return None
    needle = f'[tasks."{task_name}"]'
    # Plain [tasks.lint] is valid TOML too.
    plain = f"[tasks.{task_name}]"
    in_task = False
    body: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped in {needle, plain}:
            in_task = True
            continue
        if in_task and stripped.startswith("["):
            break
        if in_task:
            body.append(line)
    text = "\n".join(body).strip()
    if not text:
        print(f"lint-parity: {task_name} stanza missing or empty in mise.toml", file=sys.stderr)
        return None
    return text


def check_fast_weight() -> int:
    fail = 0
    body = fast_stanza_body()
    if body is None:
        return 2
    fast = set(FAST_TASK_RE.findall(body))
    for heavy in HEAVY_SLICES:
        if heavy in fast:
            print(
                f"lint-parity: heavy slice '{heavy}' in lint:fast "
                "(commit stage must stay seconds-scale)"
            )
            fail = 1
    return fail


def check_fast_depends() -> int:
    """lint:fast must stay a parallel `depends` list, not sequential `run`."""
    body = fast_stanza_body()
    if body is None:
        return 2
    if not re.search(r"^depends\s*=", body, re.MULTILINE) or re.search(
        r"^run\s*=", body, re.MULTILINE
    ):
        print(
            "lint-parity: lint:fast must use a parallel `depends` list "
            "(sequential `run` would serialize cheap independent checks)"
        )
        return 1
    return 0


def check_lint_composition() -> int:
    """lint (pre-push) runs lint:fast and markdown-push; lint:full runs lint and test."""
    fail = 0
    lint_body = task_stanza_body("lint")
    if lint_body is None:
        return 2
    if "lint:fast" not in lint_body:
        print("lint-parity: lint must run lint:fast")
        fail = 1
    if "lint:markdown-push" not in lint_body:
        print("lint-parity: lint must run lint:markdown-push")
        fail = 1
    if "test" in FAST_TASK_RE.findall(lint_body):
        print("lint-parity: lint must not run the full test suite directly")
        fail = 1

    full_body = task_stanza_body("lint:full")
    if full_body is None:
        return 2
    if not re.search(r"\bmise run lint\b", full_body):
        print("lint-parity: lint:full must run lint")
        fail = 1
    if not re.search(r"\bmise run test\b", full_body):
        print("lint-parity: lint:full must run test")
        fail = 1
    return fail


def check_ci_parity() -> int:
    """CI checks job must carry the core gate commands."""
    path = ROOT / ".github" / "workflows" / "ci.yml"
    if not path.is_file():
        print("lint-parity: cannot read .github/workflows/ci.yml", file=sys.stderr)
        return 2
    text = path.read_text(encoding="utf-8")
    fail = 0
    for token in CI_REQUIRED_TOKENS:
        if token not in text:
            print(f"lint-parity: ci.yml missing required gate token: {token!r}")
            fail = 1
    return fail


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if "--push" in argv:
        rc = push_guard()
        if rc != 0:
            return rc
    fail = 0
    tasks = mise_tasks()
    if tasks is None:
        return 2
    for check in (check_required_tasks, check_agents_mentions, check_internal_refs):
        rc = check(tasks)
        if rc == 2:
            return 2
        fail |= rc
    for check in (check_fast_weight, check_fast_depends, check_lint_composition, check_ci_parity):
        rc = check()
        if rc == 2:
            return 2
        fail |= rc
    return fail


if __name__ == "__main__":
    sys.exit(main())
