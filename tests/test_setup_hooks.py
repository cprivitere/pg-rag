from __future__ import annotations

import subprocess
from pathlib import Path

import scripts.setup_hooks as setup_hooks


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=False)


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    hooks = repo / ".githooks"
    hooks.mkdir(parents=True)
    for name in setup_hooks.EXPECTED_HOOKS:
        p = hooks / name
        p.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    proc = _git(tmp_path, "init", str(repo))
    assert proc.returncode == 0, proc.stderr
    return repo


def test_install_sets_hooks_path_and_is_idempotent(tmp_path: Path, monkeypatch) -> None:
    repo = _init_repo(tmp_path)
    monkeypatch.setattr(setup_hooks, "ROOT", repo)
    monkeypatch.setattr(setup_hooks, "HOOKS_DIR", repo / ".githooks")

    first = setup_hooks.main([])
    second = setup_hooks.main([])

    assert first == 0
    assert second == 0
    proc = _git(repo, "config", "--get", "core.hooksPath")
    assert proc.stdout.strip() == ".githooks"


def test_check_fails_when_hooks_path_missing(tmp_path: Path, monkeypatch) -> None:
    repo = _init_repo(tmp_path)
    monkeypatch.setattr(setup_hooks, "ROOT", repo)
    monkeypatch.setattr(setup_hooks, "HOOKS_DIR", repo / ".githooks")

    rc = setup_hooks.main(["--check"])

    assert rc == 1


def test_check_fails_when_hook_file_missing(tmp_path: Path, monkeypatch, capsys) -> None:
    repo = _init_repo(tmp_path)
    (repo / ".githooks" / "pre-commit").unlink()
    _git(repo, "config", "core.hooksPath", ".githooks")
    monkeypatch.setattr(setup_hooks, "ROOT", repo)
    monkeypatch.setattr(setup_hooks, "HOOKS_DIR", repo / ".githooks")

    rc = setup_hooks.main(["--check"])

    assert rc == 1
    out = capsys.readouterr().out
    assert "missing hook: .githooks/pre-commit" in out
