"""Contract: lint-parity gate catches drift between mise/CI/AGENTS lint wiring.

`scripts/check_lint_parity.py` verifies required lint tasks exist, AGENTS lint
mentions resolve, `mise run` refs resolve in mise/CI, lint:fast stays a
parallel depends list with no heavy slices, lint/lint:full composition is
correct, and CI carries the required gate tokens.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import scripts.check_lint_parity as clp


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _good_tree(tmp: Path) -> Path:
    _write(
        tmp / "mise.toml",
        """
[tasks."lint:ruff"]
run = "ruff check src scripts tests"

[tasks."lint:markdown-push"]
run = "uv run python scripts/lint_markdown_changed.py --push"

[tasks."lint:fast"]
description = "fast"
depends = ["lint:ruff", "lint:drift", "lint:commit", "lint:exec-bit", "lint:parity"]

[tasks.lint]
description = "push"
run = [
  "mise run lint:fast",
  "mise run lint:markdown-push",
]

[tasks."lint:full"]
description = "full"
run = [
  "mise run lint",
  "mise run test",
]

[tasks."lint-all"]
run = ["ruff check src scripts tests"]

[tasks.test]
run = "uv run -m pytest tests/"
""".lstrip(),
    )
    _write(
        tmp / "AGENTS.md",
        """
# Repo

## Linting

Use `mise run lint:fast` for quick checks and `mise run lint:full` for stage A.

## Other
""".lstrip(),
    )
    _write(
        tmp / ".github" / "workflows" / "ci.yml",
        """
name: CI
jobs:
  checks:
    steps:
      - run: uvx ruff check src scripts tests
      - run: uvx ruff format --check src scripts tests
      - run: uv run python scripts/check_docs.py
      - run: uv run python scripts/check_constraints.py
      - run: uvx yamllint .github
      - run: shellcheck .githooks/pre-push
      - run: uv run python scripts/lint_markdown_changed.py --base "$BASE"
      - run: uv run python scripts/check_lint_parity.py
""".lstrip(),
    )
    _write(tmp / ".githooks" / "pre-push", "#!/bin/sh\nexit 0\n")
    for name in (
        "scripts/check_docs.py",
        "scripts/check_lint_parity.py",
        "scripts/lint_markdown_changed.py",
        "scripts/check_exec_bit.py",
        "scripts/check_commit_msg.py",
    ):
        _write(tmp / name, "#!/usr/bin/env python3\n")
    _write(tmp / ".markdownlint.jsonc", "{}\n")
    _write(tmp / ".yamllint", "extends: default\n")
    _write(tmp / "ruff.toml", "line-length = 100\n")
    _write(tmp / "docs" / "TEST_CONTRACTS.md", "# t\n")
    return tmp


def test_required_tasks_present(tmp_path, monkeypatch):
    monkeypatch.setattr(clp, "ROOT", _good_tree(tmp_path))
    tasks = {"lint:fast", "lint", "lint:full", "lint-all", "test"}
    assert clp.check_required_tasks(tasks) == 0


def test_required_task_missing(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(clp, "ROOT", _good_tree(tmp_path))
    tasks = {"lint:fast", "lint", "lint-all", "test"}
    assert clp.check_required_tasks(tasks) == 1
    assert "lint:full" in capsys.readouterr().out


def test_agents_mentions_resolve(tmp_path, monkeypatch):
    monkeypatch.setattr(clp, "ROOT", _good_tree(tmp_path))
    tasks = {"lint:fast", "lint:full", "lint", "test"}
    assert clp.check_agents_mentions(tasks) == 0


def test_agents_mentions_unknown_task_fails(tmp_path, monkeypatch, capsys):
    root = _good_tree(tmp_path)
    _write(
        root / "AGENTS.md",
        "# R\n## Linting\nUse `lint:fast` and `lint:ghost`.\n## X\n",
    )
    monkeypatch.setattr(clp, "ROOT", root)
    tasks = {"lint:fast", "lint", "lint:full", "lint-all", "test"}
    assert clp.check_agents_mentions(tasks) == 1
    assert "lint:ghost" in capsys.readouterr().out


def test_internal_mise_run_refs_resolve(tmp_path, monkeypatch, capsys):
    root = _good_tree(tmp_path)
    _write(
        root / "mise.toml",
        (_good_tree(tmp_path / "other") / "mise.toml").read_text(encoding="utf-8")
        + '\n[tasks."oops"]\nrun = "mise run lint:nope"\n',
    )
    monkeypatch.setattr(clp, "ROOT", root)
    tasks = {
        "lint:fast",
        "lint",
        "lint:full",
        "lint-all",
        "test",
        "oops",
        "lint:ruff",
        "lint:markdown-push",
    }
    assert clp.check_internal_refs(tasks) == 1
    assert "lint:nope" in capsys.readouterr().out


def test_fast_depends_parallel_not_run(tmp_path, monkeypatch, capsys):
    root = _good_tree(tmp_path)
    monkeypatch.setattr(clp, "ROOT", root)
    assert clp.check_fast_depends() == 0

    _write(
        root / "mise.toml",
        """
[tasks."lint:fast"]
run = ["mise run lint:ruff"]

[tasks.lint]
run = ["mise run lint:fast", "mise run lint:markdown-push"]

[tasks."lint:full"]
run = ["mise run lint", "mise run test"]
""".lstrip(),
    )
    assert clp.check_fast_depends() == 1
    assert "parallel" in capsys.readouterr().out.lower()


def test_fast_weight_rejects_heavy_slice(tmp_path, monkeypatch, capsys):
    root = _good_tree(tmp_path)
    _write(
        root / "mise.toml",
        """
[tasks."lint:fast"]
depends = ["lint:ruff", "test"]

[tasks.lint]
run = ["mise run lint:fast", "mise run lint:markdown-push"]

[tasks."lint:full"]
run = ["mise run lint", "mise run test"]
""".lstrip(),
    )
    monkeypatch.setattr(clp, "ROOT", root)
    assert clp.check_fast_weight() == 1
    assert "heavy slice 'test'" in capsys.readouterr().out


def test_lint_composition_requires_fast_and_markdown_push(tmp_path, monkeypatch, capsys):
    root = _good_tree(tmp_path)
    _write(
        root / "mise.toml",
        """
[tasks."lint:fast"]
depends = ["lint:ruff"]

[tasks.lint]
run = ["mise run lint:fast"]

[tasks."lint:full"]
run = ["mise run lint", "mise run test"]
""".lstrip(),
    )
    monkeypatch.setattr(clp, "ROOT", root)
    assert clp.check_lint_composition() == 1
    assert "lint:markdown-push" in capsys.readouterr().out


def test_lint_full_must_run_lint_and_test(tmp_path, monkeypatch, capsys):
    root = _good_tree(tmp_path)
    _write(
        root / "mise.toml",
        """
[tasks."lint:fast"]
depends = ["lint:ruff"]

[tasks.lint]
run = ["mise run lint:fast", "mise run lint:markdown-push"]

[tasks."lint:full"]
run = ["mise run lint"]
""".lstrip(),
    )
    monkeypatch.setattr(clp, "ROOT", root)
    assert clp.check_lint_composition() == 1
    assert "must run test" in capsys.readouterr().out


def test_ci_parity_requires_gate_tokens(tmp_path, monkeypatch, capsys):
    root = _good_tree(tmp_path)
    _write(root / ".github" / "workflows" / "ci.yml", "name: CI\njobs: {}\n")
    monkeypatch.setattr(clp, "ROOT", root)
    assert clp.check_ci_parity() == 1
    out = capsys.readouterr().out
    assert "check_lint_parity.py" in out
    assert "lint_markdown_changed.py" in out


def test_push_guard_fails_closed_on_divergence(tmp_path, monkeypatch, capsys):
    root = _good_tree(tmp_path)
    monkeypatch.setattr(clp, "ROOT", root)

    def fake_git(*args):
        return subprocess.CompletedProcess(
            args=["git", *args],
            returncode=0,
            stdout="AGENTS.md\n",
            stderr="",
        )

    monkeypatch.setattr(clp, "run_git", fake_git)
    rc = clp.push_guard()
    err = capsys.readouterr().err
    assert rc == 1
    assert "uncommitted changes" in err
    assert "AGENTS.md" in err


def test_main_passes_on_good_tree(tmp_path, monkeypatch):
    root = _good_tree(tmp_path)
    monkeypatch.setattr(clp, "ROOT", root)
    monkeypatch.setattr(
        clp,
        "mise_tasks",
        lambda: {
            "lint:fast",
            "lint",
            "lint:full",
            "lint-all",
            "test",
            "lint:ruff",
            "lint:markdown-push",
            "lint:drift",
            "lint:commit",
            "lint:exec-bit",
            "lint:parity",
        },
    )
    assert clp.main([]) == 0
