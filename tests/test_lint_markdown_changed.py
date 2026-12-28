"""Contract: changed-markdown gate lints only changed in-scope markdown files.

`scripts/lint_markdown_changed.py` selects files by git diff (--base / default
worktree+unpushed / --push), excludes untracked files, fails closed when a
--push run would mask committed content with worktree changes, and invokes
markdownlint-cli2 with `.markdownlint.jsonc`.
"""

from __future__ import annotations

import subprocess
from types import SimpleNamespace

import scripts.lint_markdown_changed as lmc


def _completed(stdout: str = "", returncode: int = 0) -> subprocess.CompletedProcess[str | bytes]:
    return subprocess.CompletedProcess(
        args=["git"], returncode=returncode, stdout=stdout, stderr=""
    )


def test_in_scope_only_markdown():
    assert lmc.in_scope("README.md")
    assert lmc.in_scope("docs/guide.md")
    assert not lmc.in_scope("scripts/foo.py")
    assert not lmc.in_scope("README.txt")


def test_git_uses_nul_delimited_bytes_and_decodes_paths(monkeypatch):
    """`git()` must pass `-z`, read raw bytes, split on NUL, and decode paths
    (spaces and non-ASCII survive without core.quotePath quoting)."""
    captured: dict[str, object] = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs
        return SimpleNamespace(stdout=b"docs/caf\xc3\xa9.md\0docs/my note.md\0")

    monkeypatch.setattr(lmc.subprocess, "run", fake_run)

    paths = lmc.git("diff", "--name-only", "HEAD")

    assert paths == ["docs/café.md", "docs/my note.md"]
    cmd = captured["cmd"]
    assert cmd == ["git", "diff", "--name-only", "HEAD", "-z"]
    kwargs = captured["kwargs"]
    assert kwargs.get("capture_output") is True
    assert not kwargs.get("text")


def test_unpushed_base_prefers_upstream(monkeypatch):
    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if cmd[-1] == "@{u}":
            return _completed("abc123\n")
        raise AssertionError("should not consult origin/HEAD when upstream exists")

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert lmc.unpushed_base() == "abc123"
    assert calls == [["git", "merge-base", "HEAD", "@{u}"]]


def test_unpushed_base_falls_back_to_origin_head(monkeypatch):
    def fake_run(cmd, **kwargs):
        if cmd[-1] == "@{u}":
            raise subprocess.CalledProcessError(1, cmd)
        if cmd[-1] == "origin/HEAD":
            return _completed("def456\n")
        raise AssertionError(cmd)

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert lmc.unpushed_base() == "def456"


def test_unpushed_base_none_when_no_refs(monkeypatch):
    def fake_run(cmd, **kwargs):
        raise subprocess.CalledProcessError(1, cmd)

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert lmc.unpushed_base() is None


def test_main_base_zero_sha_falls_back_to_head1(tmp_path, monkeypatch, capsys):
    repo = tmp_path
    (repo / "docs").mkdir()
    (repo / "docs" / "a.md").write_text("# A\n", encoding="utf-8")

    def fake_git(*args):
        if args[:3] == ("diff", "--name-only", "HEAD~1"):
            return ["docs/a.md"]
        raise AssertionError(args)

    captured: dict[str, object] = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        return subprocess.CompletedProcess(args=cmd, returncode=0)

    monkeypatch.setattr(lmc, "git", fake_git)
    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(lmc, "ROOT", repo)
    monkeypatch.chdir(repo)

    rc = lmc.main(["--base", "0000000000000000000000000000000000000000"])
    err = capsys.readouterr().err

    assert rc == 0
    assert "falling back to HEAD~1" in err
    assert captured["cmd"][:2] == ["markdownlint-cli2", "--config"]


def test_main_base_mode_lints_only_changed_existing_markdown(tmp_path, monkeypatch):
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "keep.md").write_text("# Keep\n", encoding="utf-8")
    # docs/gone.md intentionally absent (deleted in diff)

    def fake_git(*args):
        if args == ("diff", "--name-only", "base", "HEAD"):
            return ["docs/keep.md", "docs/gone.md", "scripts/x.py"]
        raise AssertionError(args)

    captured: dict[str, object] = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        return subprocess.CompletedProcess(args=cmd, returncode=0)

    monkeypatch.setattr(lmc, "git", fake_git)
    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(lmc, "ROOT", tmp_path)
    monkeypatch.chdir(tmp_path)

    rc = lmc.main(["--base", "base"])

    assert rc == 0
    cmd = captured["cmd"]
    assert cmd[-1] == ":docs/keep.md"
    assert all("gone.md" not in part for part in cmd)
    assert "--config" in cmd
    assert ".markdownlint.jsonc" in cmd


def test_main_default_mode_unions_worktree_and_unpushed(tmp_path, monkeypatch):
    (tmp_path / "a.md").write_text("# a\n", encoding="utf-8")
    (tmp_path / "b.md").write_text("# b\n", encoding="utf-8")

    def fake_git(*args):
        if args == ("diff", "--name-only", "HEAD"):
            return ["a.md"]
        if args == ("diff", "--name-only", "BASE", "HEAD"):
            return ["b.md"]
        raise AssertionError(args)

    captured: dict[str, object] = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        return subprocess.CompletedProcess(args=cmd, returncode=0)

    monkeypatch.setattr(lmc, "unpushed_base", lambda: "BASE")
    monkeypatch.setattr(lmc, "git", fake_git)
    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(lmc, "ROOT", tmp_path)
    monkeypatch.chdir(tmp_path)

    rc = lmc.main([])

    assert rc == 0
    cmd = captured["cmd"]
    assert ":a.md" in cmd
    assert ":b.md" in cmd


def test_main_no_changed_markdown_returns_zero(tmp_path, monkeypatch, capsys):
    def fake_git(*args):
        if args == ("diff", "--name-only", "HEAD"):
            return ["scripts/x.py"]
        raise AssertionError(args)

    monkeypatch.setattr(lmc, "unpushed_base", lambda: None)
    monkeypatch.setattr(lmc, "git", fake_git)
    monkeypatch.setattr(lmc, "ROOT", tmp_path)
    monkeypatch.chdir(tmp_path)

    rc = lmc.main([])
    out = capsys.readouterr().out
    assert rc == 0
    assert "No changed hand-maintained markdown files." in out


def test_main_push_fails_when_no_pushed_range(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(lmc, "unpushed_base", lambda: None)
    monkeypatch.setattr(lmc, "ROOT", tmp_path)
    monkeypatch.chdir(tmp_path)

    def no_linter(cmd, **kwargs):
        raise AssertionError(f"linter must not run on no-pushed-range: {cmd}")

    monkeypatch.setattr(lmc.subprocess, "run", no_linter)

    rc = lmc.main(["--push"])
    err = capsys.readouterr().err

    assert rc == 1
    assert "Cannot determine pushed range" in err


def test_main_push_fails_closed_on_worktree_overlap(tmp_path, monkeypatch, capsys):
    (tmp_path / "README.md").write_text("# hi\n", encoding="utf-8")

    def fake_git(*args):
        if args == ("diff", "--name-only", "BASE", "HEAD"):
            return ["README.md"]
        if args == ("diff", "--name-only", "--no-renames", "HEAD"):
            return ["README.md"]
        raise AssertionError(args)

    def no_linter(cmd, **kwargs):
        raise AssertionError(f"linter must never run on worktree overlap: {cmd}")

    monkeypatch.setattr(lmc, "unpushed_base", lambda: "BASE")
    monkeypatch.setattr(lmc, "git", fake_git)
    monkeypatch.setattr(lmc.subprocess, "run", no_linter)
    monkeypatch.setattr(lmc, "ROOT", tmp_path)
    monkeypatch.chdir(tmp_path)

    rc = lmc.main(["--push"])
    err = capsys.readouterr().err

    assert rc == 1
    assert "Refusing to lint pushed Markdown with uncommitted changes" in err
    assert "README.md" in err


def test_main_push_lints_committed_markdown_when_no_overlap(tmp_path, monkeypatch):
    (tmp_path / "README.md").write_text("# hi\n", encoding="utf-8")

    def fake_git(*args):
        if args == ("diff", "--name-only", "BASE", "HEAD"):
            return ["README.md"]
        if args == ("diff", "--name-only", "--no-renames", "HEAD"):
            return []
        raise AssertionError(args)

    captured: dict[str, object] = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        return subprocess.CompletedProcess(args=cmd, returncode=0)

    monkeypatch.setattr(lmc, "unpushed_base", lambda: "BASE")
    monkeypatch.setattr(lmc, "git", fake_git)
    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(lmc, "ROOT", tmp_path)
    monkeypatch.chdir(tmp_path)

    rc = lmc.main(["--push"])

    assert rc == 0
    cmd = captured["cmd"]
    assert cmd[-1] == ":README.md"
    assert "--config" in cmd
    assert ".markdownlint.jsonc" in cmd


def test_markdownlint_env_override_is_split(tmp_path, monkeypatch):
    (tmp_path / "x.md").write_text("# x\n", encoding="utf-8")

    def fake_git(*args):
        if args == ("diff", "--name-only", "BASE", "HEAD"):
            return ["x.md"]
        raise AssertionError(args)

    captured: dict[str, object] = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        return subprocess.CompletedProcess(args=cmd, returncode=0)

    monkeypatch.setenv("MARKDOWNLINT", "npx -y markdownlint-cli2@0.24.2")
    monkeypatch.setattr(lmc, "git", fake_git)
    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(lmc, "ROOT", tmp_path)
    monkeypatch.chdir(tmp_path)

    rc = lmc.main(["--base", "BASE"])

    assert rc == 0
    cmd = captured["cmd"]
    assert cmd[:3] == ["npx", "-y", "markdownlint-cli2@0.24.2"]
    assert ":x.md" in cmd
