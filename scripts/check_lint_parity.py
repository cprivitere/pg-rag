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
import tomllib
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

# Every one of these command tokens must appear in a `run` command of the
# `checks` job in .github/workflows/ci.yml (comments and other jobs ignored).
CI_REQUIRED_TOKENS = (
    "ruff check src scripts tests",
    "ruff format --check src scripts tests",
    "scripts/check_docs.py",
    "scripts/check_constraints.py",
    "yamllint .github",
    "shellcheck .githooks/pre-push",
    "scripts/lint_markdown_changed.py",
    "scripts/check_lint_parity.py",
    "scripts/check_exec_bit.py",
)

PRE_COMMIT_REF_RE = re.compile(r"mise run ([a-z0-9:._-]+)")
LINT_MENTION_RE = re.compile(r"(?<![A-Za-z0-9_-])lint:[a-z0-9-]+")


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


def _task_defs() -> dict[str, object] | None:
    """Parse the `[tasks]` table from mise.toml (None on any parse failure)."""
    path = ROOT / "mise.toml"
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        print(f"lint-parity: cannot parse mise.toml: {exc}", file=sys.stderr)
        return None
    tasks = data.get("tasks")
    if not isinstance(tasks, dict):
        print("lint-parity: mise.toml has no [tasks] table", file=sys.stderr)
        return None
    return tasks


def _depends_list(task_def: object) -> list[str] | None:
    """The task's `depends` as a list of task names, or None if malformed."""
    if not isinstance(task_def, dict):
        return None
    deps = task_def.get("depends")
    if not isinstance(deps, list) or not all(isinstance(d, str) for d in deps):
        return None
    return deps


def _run_refs(task_def: object) -> list[str]:
    """Task names referenced via `mise run <name>` in a task's `run` value(s)."""
    if not isinstance(task_def, dict):
        return []
    run = task_def.get("run")
    if isinstance(run, str):
        commands = [run]
    elif isinstance(run, list):
        commands = [c for c in run if isinstance(c, str)]
    else:
        commands = []
    refs: list[str] = []
    for command in commands:
        refs.extend(PRE_COMMIT_REF_RE.findall(command))
    return refs


def linting_section(text: str) -> str | None:
    """The `## Linting` section body, or None when the heading is absent."""
    lines = text.splitlines()
    found = False
    in_section = False
    kept: list[str] = []
    for line in lines:
        if line.startswith("## Linting"):
            in_section = True
            found = True
            continue
        if in_section and line.startswith("## "):
            break
        if in_section:
            kept.append(line)
    if not found:
        return None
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
    if section is None or not section.strip():
        print(
            "lint-parity: AGENTS.md has no non-empty '## Linting' section",
            file=sys.stderr,
        )
        return 2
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


def check_fast_weight() -> int:
    """lint:fast's `depends` must not contain heavy slices."""
    tasks = _task_defs()
    if tasks is None:
        return 2
    deps = _depends_list(tasks.get("lint:fast")) or []
    fail = 0
    for heavy in HEAVY_SLICES:
        if heavy in deps:
            print(
                f"lint-parity: heavy slice '{heavy}' in lint:fast "
                "(commit stage must stay seconds-scale)"
            )
            fail = 1
    return fail


def check_fast_depends() -> int:
    """lint:fast must stay a non-empty parallel `depends` list, with no `run`."""
    tasks = _task_defs()
    if tasks is None:
        return 2
    fast = tasks.get("lint:fast")
    deps = _depends_list(fast)
    if not isinstance(fast, dict) or "run" in fast or not deps:
        print("lint-parity: lint:fast must use a non-empty parallel `depends` list (no `run` key)")
        return 1
    return 0


def check_lint_composition() -> int:
    """lint (pre-push) runs lint:fast and markdown-push (never test);
    lint:full runs exactly lint and test (not a prefix match on lint:fast)."""
    tasks = _task_defs()
    if tasks is None:
        return 2
    fail = 0
    lint_refs = set(_run_refs(tasks.get("lint")))
    if "lint:fast" not in lint_refs:
        print("lint-parity: lint must run lint:fast")
        fail = 1
    if "lint:markdown-push" not in lint_refs:
        print("lint-parity: lint must run lint:markdown-push")
        fail = 1
    if "test" in lint_refs:
        print("lint-parity: lint must not run the full test suite directly")
        fail = 1

    full_refs = set(_run_refs(tasks.get("lint:full")))
    if "lint" not in full_refs:
        print("lint-parity: lint:full must run lint")
        fail = 1
    if "test" not in full_refs:
        print("lint-parity: lint:full must run test")
        fail = 1
    return fail


def _strip_yaml_comment(line: str) -> str:
    """Drop a YAML comment (a `#` at start or after whitespace, outside quotes)."""
    in_single = in_double = False
    for i, ch in enumerate(line):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double and (i == 0 or line[i - 1].isspace()):
            return line[:i].rstrip()
    return line.rstrip()


def ci_checks_run_text(text: str) -> str:
    """Run-command bodies of the `checks` job in ci.yml (comments stripped)."""
    lines = [_strip_yaml_comment(line) for line in text.splitlines()]
    start = None
    for idx, line in enumerate(lines):
        if re.match(r"^  checks:\s*$", line):
            start = idx + 1
            break
    if start is None:
        return ""
    block: list[str] = []
    for line in lines[start:]:
        if line.strip():
            indent = len(line) - len(line.lstrip(" "))
            if indent <= 2:
                break
        block.append(line)
    commands: list[str] = []
    i = 0
    while i < len(block):
        line = block[i]
        m = re.match(r"^(\s*)(?:-\s+)?run:\s*(.*)$", line)
        if not m:
            i += 1
            continue
        rest = m.group(2).strip()
        if rest[:1] in ("|", ">"):
            run_indent = len(m.group(1))
            i += 1
            body: list[str] = []
            while i < len(block):
                ln = block[i]
                if ln.strip() and len(ln) - len(ln.lstrip(" ")) <= run_indent:
                    break
                body.append(ln)
                i += 1
            commands.append("\n".join(body))
            continue
        if rest:
            commands.append(rest)
        i += 1
    return "\n".join(commands)


def check_ci_parity() -> int:
    """CI `checks` job run commands must carry the core gate tokens."""
    path = ROOT / ".github" / "workflows" / "ci.yml"
    if not path.is_file():
        print("lint-parity: cannot read .github/workflows/ci.yml", file=sys.stderr)
        return 2
    run_text = ci_checks_run_text(path.read_text(encoding="utf-8"))
    fail = 0
    for token in CI_REQUIRED_TOKENS:
        if token not in run_text:
            print(f"lint-parity: ci.yml checks job missing required gate token: {token!r}")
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
