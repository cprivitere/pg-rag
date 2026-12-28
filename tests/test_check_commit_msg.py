"""Contract: commit-msg prefix warning is warn-only and never blocks.

The hook warns on missing conventional prefixes (feat/fix/impv/docs/test/build,
optional scope/bang) but always exits 0. Merge and release subjects are exempt.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check_commit_msg.py"


def _run(msg: str) -> subprocess.CompletedProcess[str]:
    tmp = Path(subprocess.os.environ.get("TEMP", "/tmp")) / "pg-rag-commit-msg-test.txt"
    tmp.write_text(msg + "\n", encoding="utf-8")
    try:
        return subprocess.run(
            [sys.executable, str(SCRIPT), str(tmp)],
            capture_output=True,
            check=False,
            text=True,
        )
    finally:
        tmp.unlink(missing_ok=True)


@pytest.mark.parametrize(
    "msg",
    [
        "fix: correct scroll behavior",
        "feat: add thing",
        "impv(scope): tidy",
        "docs: update guide",
        "test: cover edge",
        "build: bump dep",
        "feat(api)!: breaking change",
        "fix(retrieval): handle missing source",
        "Merge branch 'x' into y",
        "Merge pull request #1 from x/y",
        "release: cut v1.2.3",
        "Release: v0.1.0",
    ],
)
def test_accepted_or_exempt_messages_are_silent(msg: str):
    proc = _run(msg)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == ""


@pytest.mark.parametrize("msg", ["no prefix here", "chore: not a known prefix", "wip stuff", ""])
def test_bad_prefix_warns_but_does_not_block(msg: str):
    proc = _run(msg)
    assert proc.returncode == 0, proc.stderr
    assert "no conventional prefix" in proc.stdout.lower() or "Committing anyway" in proc.stdout


def test_missing_arg_exits_1():
    proc = subprocess.run(
        [sys.executable, str(SCRIPT)],
        capture_output=True,
        check=False,
        text=True,
    )
    assert proc.returncode == 1


def test_self_test_passes():
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--self-test"],
        capture_output=True,
        check=False,
        text=True,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "7/7 passed" in proc.stdout
