"""Contract: lint-parity gate catches drift between mise/CI/AGENTS lint wiring.

`scripts/check_lint_parity.py` verifies required lint tasks exist, AGENTS lint
mentions resolve, `mise run` refs resolve in mise/CI, lint:fast stays a
parallel depends list with no heavy slices, lint/lint:full composition is
correct, and CI carries the required gate tokens.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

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
      - run: uv run python scripts/check_exec_bit.py --base "$BASE"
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


def _good_tasks() -> set[str]:
    return {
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
    }


def _ok(
    stdout: str = "", returncode: int = 0, stderr: str = ""
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=["git"], returncode=returncode, stdout=stdout, stderr=stderr
    )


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


@pytest.mark.parametrize(
    "agents_text",
    [
        "# Repo\n\n## Commands\nNothing about linting.\n",
        "# Repo\n\n## Linting\n\n## Other\nNothing here.\n",
    ],
    ids=["missing-heading", "empty-section"],
)
def test_agents_missing_linting_section_fails_closed(tmp_path, monkeypatch, capsys, agents_text):
    root = _good_tree(tmp_path)
    _write(root / "AGENTS.md", agents_text)
    monkeypatch.setattr(clp, "ROOT", root)
    assert clp.linting_section(agents_text) in (None, "", "\n")
    assert clp.check_agents_mentions(_good_tasks()) == 2
    assert "Linting" in capsys.readouterr().err


def test_internal_mise_run_refs_resolve(tmp_path, monkeypatch, capsys):
    root = _good_tree(tmp_path)
    _write(
        root / "mise.toml",
        (_good_tree(tmp_path / "other") / "mise.toml").read_text(encoding="utf-8")
        + '\n[tasks."oops"]\nrun = "mise run lint:nope"\n',
    )
    monkeypatch.setattr(clp, "ROOT", root)
    tasks = _good_tasks() | {"oops"}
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


@pytest.mark.parametrize(
    "fast_stanza",
    [
        '[tasks."lint:fast"]\ndepends = []\n',
        '[tasks."lint:fast"]\ndepends = "lint:ruff"\n',
        '[tasks."lint:fast"]\n  run = ["mise run lint:ruff"]\n',
        '[tasks."lint:fast"]\ndescription = "fast"\n',
    ],
    ids=["empty-depends", "string-depends", "indented-run", "no-depends"],
)
def test_fast_depends_rejects_malformed_stanza(tmp_path, monkeypatch, capsys, fast_stanza):
    root = _good_tree(tmp_path)
    _write(root / "mise.toml", fast_stanza + "\n[tasks.lint]\nrun = []\n")
    monkeypatch.setattr(clp, "ROOT", root)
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


def test_fast_weight_ignores_description_and_comments(tmp_path, monkeypatch):
    root = _good_tree(tmp_path)
    _write(
        root / "mise.toml",
        """
[tasks."lint:fast"]
description = "test lint:full lint-all"
# test lint:full lint-all in a comment
depends = ["lint:ruff"]
""".lstrip(),
    )
    monkeypatch.setattr(clp, "ROOT", root)
    assert clp.check_fast_weight() == 0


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


def test_lint_composition_rejects_test_ref_in_lint(tmp_path, monkeypatch, capsys):
    root = _good_tree(tmp_path)
    _write(
        root / "mise.toml",
        """
[tasks."lint:fast"]
depends = ["lint:ruff"]

[tasks.lint]
run = [
  "mise run lint:fast",
  "mise run lint:markdown-push",
  "mise run test",
]

[tasks."lint:full"]
run = ["mise run lint", "mise run test"]
""".lstrip(),
    )
    monkeypatch.setattr(clp, "ROOT", root)
    assert clp.check_lint_composition() == 1
    assert "must not run the full test suite" in capsys.readouterr().out


def test_lint_full_requires_exact_lint_ref_not_prefix(tmp_path, monkeypatch, capsys):
    root = _good_tree(tmp_path)
    _write(
        root / "mise.toml",
        """
[tasks."lint:fast"]
depends = ["lint:ruff"]

[tasks.lint]
run = ["mise run lint:fast", "mise run lint:markdown-push"]

[tasks."lint:full"]
run = ["mise run lint:fast", "mise run lint-all", "mise run test"]
""".lstrip(),
    )
    monkeypatch.setattr(clp, "ROOT", root)
    assert clp.check_lint_composition() == 1
    assert "lint:full must run lint" in capsys.readouterr().out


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


def test_ci_parity_ignores_commented_out_steps(tmp_path, monkeypatch, capsys):
    root = _good_tree(tmp_path)
    ci = root / ".github" / "workflows" / "ci.yml"
    text = ci.read_text(encoding="utf-8").replace(
        "      - run: uv run python scripts/check_docs.py",
        "      # - run: uv run python scripts/check_docs.py",
    )
    _write(ci, text)
    monkeypatch.setattr(clp, "ROOT", root)
    assert clp.check_ci_parity() == 1
    assert "scripts/check_docs.py" in capsys.readouterr().out


def test_ci_parity_scopes_tokens_to_checks_job(tmp_path, monkeypatch, capsys):
    root = _good_tree(tmp_path)
    ci = root / ".github" / "workflows" / "ci.yml"
    text = ci.read_text(encoding="utf-8").replace(
        "      - run: uv run python scripts/check_docs.py\n",
        "",
    )
    text += "\n  test:\n    steps:\n      - run: uv run python scripts/check_docs.py\n"
    _write(ci, text)
    monkeypatch.setattr(clp, "ROOT", root)
    assert clp.check_ci_parity() == 1
    assert "scripts/check_docs.py" in capsys.readouterr().out


def test_ci_checks_run_text_ignores_comments_and_quoted_hashes():
    text = (
        "jobs:\n"
        "  checks:\n"
        "    steps:\n"
        "      - name: Markdown\n"
        "        run: |\n"
        "          # commented token scripts/check_docs.py\n"
        '          npx markdownlint "#node_modules"\n'
        "  other:\n"
        "    steps:\n"
        "      - run: uv run python scripts/check_constraints.py\n"
    )
    run_text = clp.ci_checks_run_text(text)
    assert "scripts/check_docs.py" not in run_text
    assert "check_constraints.py" not in run_text
    assert "#node_modules" in run_text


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
    monkeypatch.setattr(clp, "mise_tasks", _good_tasks)
    assert clp.main([]) == 0


def test_main_push_diverged_returns_1_and_skips_checks(tmp_path, monkeypatch):
    root = _good_tree(tmp_path)
    monkeypatch.setattr(clp, "ROOT", root)
    monkeypatch.setattr(clp, "run_git", lambda *a: _ok("AGENTS.md\n"))

    def boom():
        raise AssertionError("checks must not run when --push guard fails")

    monkeypatch.setattr(clp, "mise_tasks", boom)
    assert clp.main(["--push"]) == 1


def test_main_push_clean_returns_zero(tmp_path, monkeypatch):
    root = _good_tree(tmp_path)
    monkeypatch.setattr(clp, "ROOT", root)
    monkeypatch.setattr(clp, "run_git", lambda *a: _ok(""))
    monkeypatch.setattr(clp, "mise_tasks", _good_tasks)
    assert clp.main(["--push"]) == 0


def test_main_push_git_error_returns_2(tmp_path, monkeypatch, capsys):
    root = _good_tree(tmp_path)
    monkeypatch.setattr(clp, "ROOT", root)
    monkeypatch.setattr(clp, "run_git", lambda *a: _ok(returncode=128, stderr="fatal"))
    assert clp.main(["--push"]) == 2
    assert "git diff failed" in capsys.readouterr().err


def test_main_propagates_failing_agents_check(tmp_path, monkeypatch):
    root = _good_tree(tmp_path)
    _write(root / "AGENTS.md", "# R\n## Linting\nUse `lint:ghost`.\n## X\n")
    monkeypatch.setattr(clp, "ROOT", root)
    monkeypatch.setattr(clp, "mise_tasks", _good_tasks)
    assert clp.main([]) == 1


def test_main_propagates_failing_composition_check(tmp_path, monkeypatch):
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
    monkeypatch.setattr(clp, "mise_tasks", _good_tasks)
    assert clp.main([]) == 1


def test_main_propagates_failing_fast_weight_check(tmp_path, monkeypatch):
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
    monkeypatch.setattr(clp, "mise_tasks", _good_tasks)
    assert clp.main([]) == 1


def test_main_propagates_failing_ci_check(tmp_path, monkeypatch):
    root = _good_tree(tmp_path)
    ci = root / ".github" / "workflows" / "ci.yml"
    _write(
        ci,
        ci.read_text(encoding="utf-8").replace(
            "      - run: uv run python scripts/check_docs.py\n", ""
        ),
    )
    monkeypatch.setattr(clp, "ROOT", root)
    monkeypatch.setattr(clp, "mise_tasks", _good_tasks)
    assert clp.main([]) == 1


def test_main_missing_required_task_returns_1(tmp_path, monkeypatch, capsys):
    root = _good_tree(tmp_path)
    monkeypatch.setattr(clp, "ROOT", root)
    monkeypatch.setattr(clp, "mise_tasks", lambda: _good_tasks() - {"lint:full"})
    assert clp.main([]) == 1
    assert "required task 'lint:full'" in capsys.readouterr().out


_GOOD_TREE_TASKS = {
    "lint:ruff",
    "lint:markdown-push",
    "lint:fast",
    "lint",
    "lint:full",
    "lint-all",
    "test",
}


def test_mise_tasks_parses_toml_without_mise_binary(tmp_path, monkeypatch):
    """CI has no mise binary: mise_tasks() must come from mise.toml alone."""
    root = _good_tree(tmp_path)
    monkeypatch.setattr(clp, "ROOT", root)

    def boom(*args, **kwargs):
        raise AssertionError("mise_tasks must not shell out")

    monkeypatch.setattr(clp.subprocess, "run", boom)
    assert clp.mise_tasks() == _GOOD_TREE_TASKS


def test_mise_tasks_missing_file_fails_loud(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(clp, "ROOT", tmp_path)
    assert clp.mise_tasks() is None
    assert "cannot read mise.toml" in capsys.readouterr().err


def test_mise_tasks_malformed_toml_fails_loud(tmp_path, monkeypatch, capsys):
    _write(tmp_path / "mise.toml", "[tasks\nbroken\n")
    monkeypatch.setattr(clp, "ROOT", tmp_path)
    assert clp.mise_tasks() is None
    assert "cannot parse mise.toml" in capsys.readouterr().err


def test_mise_tasks_empty_tasks_fails_loud(tmp_path, monkeypatch, capsys):
    _write(tmp_path / "mise.toml", "[tasks]\n")
    monkeypatch.setattr(clp, "ROOT", tmp_path)
    assert clp.mise_tasks() is None
    assert "empty mise task list" in capsys.readouterr().err


def test_main_missing_mise_toml_returns_2(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(clp, "ROOT", tmp_path)
    assert clp.main([]) == 2
    assert "cannot read mise.toml" in capsys.readouterr().err
