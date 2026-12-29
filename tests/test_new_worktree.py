from __future__ import annotations

import subprocess
from pathlib import Path

import scripts.new_worktree as new_worktree


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=False)


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    assert _git(repo, "init").returncode == 0
    assert _git(repo, "config", "user.email", "t@example.com").returncode == 0
    assert _git(repo, "config", "user.name", "Test").returncode == 0
    (repo / "README.md").write_text("hi\n", encoding="utf-8")
    assert _git(repo, "add", "README.md").returncode == 0
    assert _git(repo, "commit", "-m", "init").returncode == 0
    return repo


def test_creates_worktree_and_prints_baseline(tmp_path: Path, monkeypatch, capsys) -> None:
    repo = _init_repo(tmp_path)
    monkeypatch.setattr(new_worktree, "ROOT", repo)

    rc = new_worktree.main(["ticket-1", "--base", "HEAD", "--no-sync"])

    assert rc == 0
    out = capsys.readouterr().out
    expected = tmp_path / ".herdr" / "worktrees" / "repo" / "ticket-1"
    assert expected.exists()
    assert f"worktree: {expected}" in out
    assert "branch:   ticket-1" in out
    assert "base:     HEAD @" in out
    assert "sync:     skipped" in out
    # worktree is on the requested branch
    head = _git(expected, "branch", "--show-current")
    assert head.stdout.strip() == "ticket-1"


def test_default_path_uses_herdr_layout_and_sanitizes(monkeypatch, tmp_path: Path) -> None:
    repo = tmp_path / "myrepo"
    repo.mkdir()
    monkeypatch.setattr(new_worktree, "ROOT", repo)

    path = new_worktree.default_path("feat/thing")

    assert path == tmp_path / ".herdr" / "worktrees" / "myrepo" / "feat-thing"


def test_missing_base_returns_error(tmp_path: Path, monkeypatch, capsys) -> None:
    repo = _init_repo(tmp_path)
    monkeypatch.setattr(new_worktree, "ROOT", repo)

    rc = new_worktree.main(["x", "--base", "nope", "--no-sync"])

    assert rc != 0
