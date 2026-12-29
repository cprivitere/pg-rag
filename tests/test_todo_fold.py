from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _run(*args: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "todo_fold.py"), *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def test_fold_appends_unmatched_bullets_under_dated_heading(tmp_path: Path) -> None:
    todo = tmp_path / "TODO.md"
    inbox = tmp_path / ".scratch" / "inbox"
    _write(
        todo,
        "# Backlog\n\n## Open\n\n- [ ] **Existing** — keep. **Effort:** S **Impact:** low — Suspects: x\n",
    )
    _write(
        inbox / "a.md",
        "- [ ] **New thing** — do it. **Effort:** S **Impact:** high — Suspects: y\n",
    )

    proc = _run("--todo", str(todo), "--inbox", str(inbox), "--today", "2026-12-28", cwd=tmp_path)

    assert proc.returncode == 0, proc.stdout + proc.stderr
    out = todo.read_text(encoding="utf-8")
    assert "### Folded 2026-12-28" in out
    assert "- [ ] **New thing** — do it. **Effort:** S **Impact:** high — Suspects: y" in out
    assert out.count("- [ ] **Existing**") == 1
    assert "+1 bullet(s)" in proc.stdout
    assert not (inbox / "a.md").exists()


def test_fold_is_idempotent_and_dedupes(tmp_path: Path) -> None:
    todo = tmp_path / "TODO.md"
    inbox = tmp_path / ".scratch" / "inbox"
    _write(
        todo,
        "# Backlog\n\n## Open\n\n- [ ] **Existing** — keep. **Effort:** S **Impact:** low — Suspects: x\n",
    )
    _write(
        inbox / "a.md",
        "- [ ] **Existing** — keep. **Effort:** S **Impact:** low — Suspects: x\n"
        "- [ ] **New thing** — do it. **Effort:** S **Impact:** high — Suspects: y\n"
        "- [ ] **New thing** — do it. **Effort:** S **Impact:** high — Suspects: y\n",
    )

    first = _run("--todo", str(todo), "--inbox", str(inbox), "--today", "2026-12-28", cwd=tmp_path)
    second = _run("--todo", str(todo), "--inbox", str(inbox), "--today", "2026-12-28", cwd=tmp_path)

    assert first.returncode == 0, first.stdout + first.stderr
    assert second.returncode == 0, second.stdout + second.stderr
    out = todo.read_text(encoding="utf-8")
    assert out.count("- [ ] **New thing**") == 1
    assert "nothing to fold" in second.stdout.lower()
    # running again with no inbox files is also a no-op
    third = _run("--todo", str(todo), "--inbox", str(inbox), "--today", "2026-12-28", cwd=tmp_path)
    assert "nothing to fold" in third.stdout.lower()


def test_fold_prunes_already_tracked_bullets_from_inbox(tmp_path: Path) -> None:
    todo = tmp_path / "TODO.md"
    inbox = tmp_path / ".scratch" / "inbox"
    _write(
        todo,
        "# Backlog\n\n## Open\n\n- [ ] **Already tracked** — x. **Effort:** S **Impact:** low — Suspects: z\n",
    )
    _write(
        inbox / "a.md",
        "- [ ] **Already tracked** — x. **Effort:** S **Impact:** low — Suspects: z\n",
    )

    proc = _run("--todo", str(todo), "--inbox", str(inbox), "--today", "2026-12-28", cwd=tmp_path)

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "nothing to fold" not in proc.stdout.lower()
    assert "1 inbox file(s) pruned" in proc.stdout
    assert not (inbox / "a.md").exists()
    out = todo.read_text(encoding="utf-8")
    assert out.count("- [ ] **Already tracked**") == 1


def test_dry_run_makes_no_changes(tmp_path: Path) -> None:
    todo = tmp_path / "TODO.md"
    inbox = tmp_path / ".scratch" / "inbox"
    before = "# Backlog\n\n## Open\n\n- [ ] **Existing** — keep. **Effort:** S **Impact:** low — Suspects: x\n"
    inbox_text = "- [ ] **New thing** — do it. **Effort:** S **Impact:** high — Suspects: y\n"
    _write(todo, before)
    _write(inbox / "a.md", inbox_text)

    proc = _run(
        "--todo",
        str(todo),
        "--inbox",
        str(inbox),
        "--today",
        "2026-12-28",
        "--dry-run",
        cwd=tmp_path,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert todo.read_text(encoding="utf-8") == before
    assert (inbox / "a.md").read_text(encoding="utf-8") == inbox_text
    assert "+1 bullet(s)" in proc.stdout


def test_missing_inbox_is_noop(tmp_path: Path) -> None:
    todo = tmp_path / "TODO.md"
    _write(
        todo,
        "# Backlog\n\n## Open\n\n- [ ] **Existing** — keep. **Effort:** S **Impact:** low — Suspects: x\n",
    )

    proc = _run(
        "--todo",
        str(todo),
        "--inbox",
        str(tmp_path / ".scratch" / "inbox"),
        "--today",
        "2026-12-28",
        cwd=tmp_path,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "nothing to fold" in proc.stdout.lower()


def test_done_deletes_unique_matching_entry(tmp_path: Path) -> None:
    todo = tmp_path / "TODO.md"
    _write(
        todo,
        "# Backlog\n\n## Open\n\n"
        "- [ ] **Stall/work-order pricing surface** — x. **Effort:** L **Impact:** medium — Suspects: a\n"
        "- [ ] **Ingredient-name routing for multi-item recipe pricing questions** — y. **Effort:** M **Impact:** medium — Suspects: b\n",
    )

    proc = _run("--todo", str(todo), "--done", "work-order pricing", cwd=tmp_path)

    assert proc.returncode == 0, proc.stdout + proc.stderr
    out = todo.read_text(encoding="utf-8")
    assert "Stall/work-order pricing surface" not in out
    assert "Ingredient-name routing" in out
    assert "removed 1 entry" in proc.stdout.lower()


def test_done_errors_on_ambiguous_match(tmp_path: Path) -> None:
    todo = tmp_path / "TODO.md"
    _write(
        todo,
        "# Backlog\n\n## Open\n\n"
        "- [ ] **Alpha thing** — x. **Effort:** S **Impact:** low — Suspects: a\n"
        "- [ ] **Alpha other** — y. **Effort:** S **Impact:** low — Suspects: b\n",
    )

    proc = _run("--todo", str(todo), "--done", "alpha", cwd=tmp_path)

    assert proc.returncode == 1
    assert "be more specific" in proc.stderr.lower()
    assert "Alpha thing" in todo.read_text(encoding="utf-8")


def test_done_errors_when_missing(tmp_path: Path) -> None:
    todo = tmp_path / "TODO.md"
    _write(
        todo,
        "# Backlog\n\n## Open\n\n- [ ] **Existing** — keep. **Effort:** S **Impact:** low — Suspects: x\n",
    )

    proc = _run("--todo", str(todo), "--done", "nope", cwd=tmp_path)

    assert proc.returncode == 1
    assert "no todo entry matches" in proc.stderr.lower()
