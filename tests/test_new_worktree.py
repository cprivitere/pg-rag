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


def test_remove_worktree_and_branch(tmp_path: Path, monkeypatch, capsys) -> None:
    """Post-merge cleanup: `--remove <name>` removes the sibling worktree and
    deletes its branch, so no merged worktree or branch accumulates."""
    repo = _init_repo(tmp_path)
    monkeypatch.setattr(new_worktree, "ROOT", repo)
    assert new_worktree.main(["ticket-1", "--base", "HEAD", "--no-sync"]) == 0
    path = tmp_path / ".herdr" / "worktrees" / "repo" / "ticket-1"
    assert path.exists()

    rc = new_worktree.main(["ticket-1", "--remove"])

    assert rc == 0
    out = capsys.readouterr().out
    assert "removed" in out
    assert "deleted" in out
    assert not path.exists()
    assert _git(repo, "branch", "--list", "ticket-1").stdout.strip() == ""


def test_remove_deletes_branch_merged_into_origin_main_when_head_trails(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """The shared checkout's HEAD lags origin/main, so plain `git branch -d`
    would refuse a branch merged there. `--remove` force-deletes the branch
    when it is an ancestor of origin/main, and leaves a genuinely unmerged
    branch in place with a message."""
    repo = _init_repo(tmp_path)
    monkeypatch.setattr(new_worktree, "ROOT", repo)

    # Merged ticket: branch has a commit ahead of local main, recorded as
    # origin/main (the local HEAD stays at the base commit).
    assert new_worktree.main(["merged-ticket", "--base", "HEAD", "--no-sync"]) == 0
    wt = tmp_path / ".herdr" / "worktrees" / "repo" / "merged-ticket"
    (wt / "file.txt").write_text("x\n", encoding="utf-8")
    assert _git(wt, "add", "file.txt").returncode == 0
    assert _git(wt, "commit", "-m", "ticket commit").returncode == 0
    ticket_sha = _git(wt, "rev-parse", "HEAD").stdout.strip()
    assert _git(repo, "update-ref", "refs/remotes/origin/main", ticket_sha).returncode == 0

    assert new_worktree.main(["merged-ticket", "--remove"]) == 0
    assert _git(repo, "branch", "--list", "merged-ticket").stdout.strip() == ""

    # Unmerged ticket: the worktree goes, the branch survives the `-d` refusal.
    assert new_worktree.main(["open-ticket", "--base", "HEAD", "--no-sync"]) == 0
    wt2 = tmp_path / ".herdr" / "worktrees" / "repo" / "open-ticket"
    (wt2 / "file2.txt").write_text("y\n", encoding="utf-8")
    assert _git(wt2, "add", "file2.txt").returncode == 0
    assert _git(wt2, "commit", "-m", "unmerged").returncode == 0

    assert new_worktree.main(["open-ticket", "--remove"]) == 0
    out = capsys.readouterr().out
    assert "left in place" in out
    assert "open-ticket" in _git(repo, "branch", "--list", "open-ticket").stdout


def test_remove_uses_worktree_branch_not_the_name_slug(tmp_path: Path, monkeypatch, capsys) -> None:
    """`--remove` must delete the branch recorded for the worktree (a custom
    --branch, or a `/` name whose dir was slugified) — guessing from `name`
    leaves the real branch behind and could delete an unrelated same-named
    branch."""
    repo = _init_repo(tmp_path)
    monkeypatch.setattr(new_worktree, "ROOT", repo)
    # An unrelated branch with the worktree's name must survive the removal,
    # and an explicit --branch must not redirect the delete either — the
    # recorded branch wins.
    assert _git(repo, "branch", "ticket").returncode == 0
    assert _git(repo, "branch", "other").returncode == 0
    assert (
        new_worktree.main(["ticket", "--branch", "feat/ticket", "--base", "HEAD", "--no-sync"]) == 0
    )

    assert new_worktree.main(["ticket", "--remove", "--branch", "other"]) == 0
    branches = _git(repo, "branch", "--list", "--format=%(refname:short)").stdout.split()
    assert "feat/ticket" not in branches
    assert "ticket" in branches
    assert "other" in branches

    # A name containing `/` (slugified dir, branch keeps `/`) also resolves.
    assert new_worktree.main(["backlog/x", "--base", "HEAD", "--no-sync"]) == 0
    assert new_worktree.main(["backlog/x", "--remove"]) == 0
    branches = _git(repo, "branch", "--list", "--format=%(refname:short)").stdout.split()
    assert "backlog/x" not in branches


def test_remove_detached_head_worktree_deletes_no_branch(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """A registered detached-HEAD worktree has no branch to delete — even with
    an explicit --branch passed, nothing is deleted."""
    repo = _init_repo(tmp_path)
    monkeypatch.setattr(new_worktree, "ROOT", repo)
    assert _git(repo, "branch", "keep").returncode == 0
    det = tmp_path / "detached"
    assert _git(repo, "worktree", "add", "--detach", str(det), "HEAD").returncode == 0

    assert new_worktree.remove("det", branch="keep", path=det) == 0
    assert "detached HEAD" in capsys.readouterr().out
    assert "keep" in _git(repo, "branch", "--list", "keep").stdout
    assert not det.exists()


def test_remove_resolves_absolute_path_with_dotdot(tmp_path: Path, monkeypatch) -> None:
    """An absolute --path carrying `..` must still match the registered
    worktree path (both sides resolved before comparison)."""
    repo = _init_repo(tmp_path)
    monkeypatch.setattr(new_worktree, "ROOT", repo)
    wt = tmp_path / "wt"
    assert new_worktree.main(["relticket", "--base", "HEAD", "--no-sync", "--path", str(wt)]) == 0
    (tmp_path / "dummy").mkdir()

    assert new_worktree.remove("relticket", path=tmp_path / "dummy" / ".." / "wt") == 0
    assert not wt.exists()


def test_remove_missing_worktree_is_reported_without_error(tmp_path: Path, monkeypatch, capsys):
    """Removing an already-gone worktree is an idempotent cleanup (the branch,
    if any, is still deleted); a path that exists but is not a registered
    worktree is an error, not a recursive delete."""
    repo = _init_repo(tmp_path)
    monkeypatch.setattr(new_worktree, "ROOT", repo)

    assert new_worktree.main(["gone", "--remove"]) == 0
    assert "already gone" in capsys.readouterr().out

    stray = tmp_path / ".herdr" / "worktrees" / "repo" / "stray"
    stray.mkdir(parents=True)
    (stray / "keep.txt").write_text("x", encoding="utf-8")
    assert new_worktree.main(["stray", "--remove"]) == 1
    assert (stray / "keep.txt").exists()  # never an unregistered recursive delete
