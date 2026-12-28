"""Contract: new scripts/githooks carry exec bit + shebang; tracked flips are caught.

`scripts/check_exec_bit.py` guards new `.py`/`.sh` scripts and `.githooks/*`
files: new files must be mode 100755 in the git index (or executable on disk
when untracked) and must start with a shebang. Tracked 755->644 flips fail in
the worktree diff and in the committed `--base` range. Raw-diff parsing is
NUL-safe.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import scripts.check_exec_bit as ceb

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check_exec_bit.py"


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "scripts").mkdir()
    (repo / ".githooks").mkdir()
    (repo / "README.md").write_text("seed\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "seed")
    return repo


def _grant_exec(repo: Path, rel: str) -> None:
    """Grant +x in the worktree AND the index.

    `git update-index --chmod=+x` alone only edits the index; on POSIX with
    core.fileMode=true the 0644 worktree file then reads as an unstaged
    755->644 loss.
    """
    (repo / rel).chmod(0o755)
    _git(repo, "update-index", "--chmod=+x", rel)


def test_self_test_passes():
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--self-test"],
        capture_output=True,
        check=False,
        text=True,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "FAIL " not in proc.stdout


def test_in_scope_covers_scripts_and_githooks():
    assert ceb.is_in_scope("scripts/foo.py")
    assert ceb.is_in_scope("scripts/foo.sh")
    assert ceb.is_in_scope(".githooks/pre-push")
    assert ceb.is_in_scope(".githooks/commit-msg")
    assert not ceb.is_in_scope(".githooks/nested/hook")
    assert not ceb.is_in_scope("docs/README.md")
    assert not ceb.is_in_scope("src/pgrag/cli.py")


def test_parse_raw_modes_is_nul_safe_and_handles_renames():
    raw = (
        ":100755 100644 aaa bbb M\0scripts/foo.py\0"
        ":100644 100644 a b M\0src/x.rs\0"
        ":100755 100644 a b R100\0scripts/old.sh\0scripts/new.sh\0"
    )
    assert ceb.parse_raw_modes(raw) == {
        "scripts/foo.py": ("100755", "100644"),
        "src/x.rs": ("100644", "100644"),
        "scripts/new.sh": ("100755", "100644"),
    }
    assert ceb.parse_raw_modes("") == {}
    assert ceb.parse_raw_modes(':100755 100644 a b M\0scripts/we"ird.py\0') == {
        'scripts/we"ird.py': ("100755", "100644")
    }


def test_new_python_script_missing_exec_bit_is_reported(tmp_path, monkeypatch):
    repo = _init_repo(tmp_path)
    bad = repo / "scripts" / "new_tool.py"
    bad.write_text("#!/usr/bin/env python3\nprint('hi')\n", encoding="utf-8")
    _git(repo, "add", "scripts/new_tool.py")
    # Force index mode to 100644 (non-executable) even on systems where the
    # file ended up executable on disk.
    _git(repo, "update-index", "--chmod=-x", "scripts/new_tool.py")

    monkeypatch.setattr(ceb, "ROOT", repo)
    monkeypatch.chdir(repo)
    rc = ceb.main([])

    assert rc == 1
    # should have reported the staged mode problem


def test_new_githook_missing_exec_bit_is_reported(tmp_path, monkeypatch, capsys):
    repo = _init_repo(tmp_path)
    hook = repo / ".githooks" / "pre-commit"
    hook.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    _git(repo, "add", ".githooks/pre-commit")
    _git(repo, "update-index", "--chmod=-x", ".githooks/pre-commit")

    monkeypatch.setattr(ceb, "ROOT", repo)
    monkeypatch.chdir(repo)
    rc = ceb.main([])
    out = capsys.readouterr().out

    assert rc == 1
    assert ".githooks/pre-commit" in out
    assert "not executable" in out
    assert "chmod +x .githooks/pre-commit" in out
    assert "git update-index --chmod=+x .githooks/pre-commit" in out


def test_new_script_with_exec_bit_and_shebang_passes(tmp_path, monkeypatch, capsys):
    repo = _init_repo(tmp_path)
    good = repo / "scripts" / "new_tool.py"
    good.write_text("#!/usr/bin/env python3\nprint('hi')\n", encoding="utf-8")
    _git(repo, "add", "scripts/new_tool.py")
    _grant_exec(repo, "scripts/new_tool.py")

    monkeypatch.setattr(ceb, "ROOT", repo)
    monkeypatch.chdir(repo)
    rc = ceb.main([])
    out = capsys.readouterr().out

    assert rc == 0, out


def test_executable_script_missing_shebang_is_reported(tmp_path, monkeypatch, capsys):
    repo = _init_repo(tmp_path)
    bad = repo / "scripts" / "no_shebang.py"
    bad.write_text('"""No shebang."""\nprint("hi")\n', encoding="utf-8")
    _git(repo, "add", "scripts/no_shebang.py")
    _grant_exec(repo, "scripts/no_shebang.py")

    monkeypatch.setattr(ceb, "ROOT", repo)
    monkeypatch.chdir(repo)
    rc = ceb.main([])
    out = capsys.readouterr().out

    assert rc == 1
    assert "no line-1 shebang" in out


def test_lost_exec_flip_hints_match_stage(monkeypatch):
    """Unstaged loss is fixed by chmod alone; staged/committed need both."""
    raw_committed = ":100755 100644 a b M\0scripts/committed.py\0"
    raw_staged = ":100755 100644 a b M\0scripts/staged.py\0"
    raw_unstaged = ":100755 100644 a b M\0scripts/unstaged.py\0"

    def fake_git(*args):
        if "--cached" in args:
            return raw_staged
        if args[-1] == "HEAD":
            return raw_committed
        return raw_unstaged

    monkeypatch.setattr(ceb, "git_check_stdout", fake_git)
    lines = ceb.lost_exec_flips("HEAD~1")
    by_path = {line.split(":", 1)[0]: line for line in lines}
    assert "fix: chmod +x scripts/unstaged.py" in by_path["scripts/unstaged.py"]
    assert "update-index" not in by_path["scripts/unstaged.py"]
    for path in ("scripts/staged.py", "scripts/committed.py"):
        assert f"fix: chmod +x {path} && git update-index --chmod=+x {path}" in by_path[path]


def test_tracked_exec_flip_to_644_is_reported(tmp_path, monkeypatch, capsys):
    repo = _init_repo(tmp_path)
    tool = repo / "scripts" / "tool.py"
    tool.write_text("#!/usr/bin/env python3\nprint('ok')\n", encoding="utf-8")
    _git(repo, "add", "scripts/tool.py")
    _grant_exec(repo, "scripts/tool.py")
    _git(repo, "commit", "-m", "add tool")

    # Flip the tracked mode to non-executable in the index.
    _git(repo, "update-index", "--chmod=-x", "scripts/tool.py")

    monkeypatch.setattr(ceb, "ROOT", repo)
    monkeypatch.chdir(repo)
    rc = ceb.main([])
    out = capsys.readouterr().out

    assert rc == 1
    assert "executable bit lost" in out
    assert "scripts/tool.py" in out


def test_tracked_githook_exec_flip_to_644_is_reported(tmp_path, monkeypatch, capsys):
    repo = _init_repo(tmp_path)
    hook = repo / ".githooks" / "pre-push"
    hook.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    _git(repo, "add", ".githooks/pre-push")
    _grant_exec(repo, ".githooks/pre-push")
    _git(repo, "commit", "-m", "add hook")

    _git(repo, "update-index", "--chmod=-x", ".githooks/pre-push")

    monkeypatch.setattr(ceb, "ROOT", repo)
    monkeypatch.chdir(repo)
    rc = ceb.main([])
    out = capsys.readouterr().out

    assert rc == 1
    assert ".githooks/pre-push" in out
    assert "executable bit lost" in out


def test_base_mode_detects_committed_exec_flip(tmp_path, monkeypatch, capsys):
    """A committed 755->644 flip inside the base..HEAD range is caught (clean CI)."""
    repo = _init_repo(tmp_path)
    tool = repo / "scripts" / "tool.py"
    tool.write_text("#!/usr/bin/env python3\nprint('ok')\n", encoding="utf-8")
    _git(repo, "add", "scripts/tool.py")
    _grant_exec(repo, "scripts/tool.py")
    _git(repo, "commit", "-m", "add tool")
    _git(repo, "update-index", "--chmod=-x", "scripts/tool.py")
    _git(repo, "commit", "-m", "drop exec bit")

    monkeypatch.setattr(ceb, "ROOT", repo)
    monkeypatch.chdir(repo)
    rc = ceb.main(["--base", "HEAD~1"])
    out = capsys.readouterr().out

    assert rc == 1
    assert "executable bit lost" in out
    assert "committed 100755->100644" in out
    assert "scripts/tool.py" in out


def test_base_mode_ignores_exec_gain(tmp_path, monkeypatch, capsys):
    """644->755 is not a lost bit and must not fail the base-range scan."""
    repo = _init_repo(tmp_path)
    tool = repo / "scripts" / "tool.py"
    tool.write_text("#!/usr/bin/env python3\nprint('ok')\n", encoding="utf-8")
    _git(repo, "add", "scripts/tool.py")
    _git(repo, "update-index", "--chmod=-x", "scripts/tool.py")
    _git(repo, "commit", "-m", "add tool non-exec")
    _grant_exec(repo, "scripts/tool.py")
    _git(repo, "commit", "-m", "grant exec bit")

    monkeypatch.setattr(ceb, "ROOT", repo)
    monkeypatch.chdir(repo)
    rc = ceb.main(["--base", "HEAD~1"])

    assert rc == 0, capsys.readouterr().out
