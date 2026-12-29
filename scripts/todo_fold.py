#!/usr/bin/env python3
"""Fold local .scratch/inbox bullets into TODO.md (open-only backlog).

Reads ``- [ ]`` bullets from ``.scratch/inbox/*.md``, appends unmatched ones to
TODO.md under a dated fold heading, prunes folded/duplicate inbox bullets, and
optionally opens a docs-only PR. Idempotent: a second run with no new inbox
items makes no changes.
"""

from __future__ import annotations

import argparse
import datetime as dt
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_INBOX = ROOT / ".scratch" / "inbox"
DEFAULT_TODO = ROOT / "TODO.md"
BULLET_RE = re.compile(r"^- \[ \] (?P<text>.+\S)\s*$")


def _normalize(text: str) -> str:
    return " ".join(text.strip().split()).casefold()


def _read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _parse_bullets(text: str) -> list[str]:
    out: list[str] = []
    for line in text.splitlines():
        m = BULLET_RE.match(line)
        if m:
            out.append(m.group("text").strip())
    return out


def _todo_bullet_keys(todo_text: str) -> set[str]:
    return {_normalize(b) for b in _parse_bullets(todo_text)}


def collect_inbox(inbox_dir: Path) -> tuple[list[str], dict[Path, str]]:
    """Return (bullets in file order, original text per file)."""
    bullets: list[str] = []
    originals: dict[Path, str] = {}
    if not inbox_dir.exists():
        return bullets, originals
    for path in sorted(inbox_dir.glob("*.md")):
        text = _read_text(path)
        originals[path] = text
        bullets.extend(_parse_bullets(text))
    return bullets, originals


def fold_into_todo(todo_text: str, new_bullets: list[str], *, today: str) -> str:
    if not new_bullets:
        return todo_text
    heading = f"### Folded {today}"
    lines = todo_text.rstrip("\n").splitlines()

    # Find or create the dated fold heading.
    if heading not in lines:
        # Place after the last existing folded heading block, else at end of file.
        insert_at = len(lines)
        for i, line in enumerate(lines):
            if line.startswith("### Folded "):
                # skip past this heading's bullets/blank lines
                j = i + 1
                while j < len(lines) and (lines[j].startswith("- [ ] ") or lines[j].strip() == ""):
                    j += 1
                insert_at = j
        block = ["", heading, ""]
        block.extend(f"- [ ] {b}" for b in new_bullets)
        lines[insert_at:insert_at] = block
    else:
        idx = lines.index(heading)
        # Insert after heading and any existing bullets in that section.
        j = idx + 1
        while j < len(lines) and lines[j].strip() == "":
            j += 1
        while j < len(lines) and lines[j].startswith("- [ ] "):
            j += 1
        add = [f"- [ ] {b}" for b in new_bullets]
        lines[j:j] = add

    return "\n".join(lines).rstrip("\n") + "\n"


def prune_inbox_file(text: str, folded_keys: set[str]) -> str | None:
    """Return rewritten file text, or None when the file should be deleted."""
    kept: list[str] = []
    changed = False
    for line in text.splitlines():
        m = BULLET_RE.match(line)
        if m and _normalize(m.group("text")) in folded_keys:
            changed = True
            continue
        kept.append(line)
    if not changed:
        return text
    # Drop trailing blank lines left behind.
    while kept and kept[-1].strip() == "":
        kept.pop()
    if not any(line.strip() for line in kept):
        return None
    return "\n".join(kept).rstrip("\n") + "\n"


def plan_fold(
    inbox_dir: Path, todo_path: Path, *, today: str
) -> tuple[str, dict[Path, str | None], list[str]]:
    """Compute (new_todo_text, inbox_rewrites, added_bullets)."""
    todo_text = _read_text(todo_path) if todo_path.exists() else "# Backlog\n\n## Open\n"
    existing = _todo_bullet_keys(todo_text)
    bullets, originals = collect_inbox(inbox_dir)

    seen: set[str] = set()
    added: list[str] = []
    for b in bullets:
        key = _normalize(b)
        if key in existing or key in seen:
            continue
        seen.add(key)
        added.append(b)

    # Prune anything already in TODO (including newly added) from inbox.
    prune_keys = existing | {_normalize(b) for b in added}
    rewrites: dict[Path, str | None] = {}
    for path, text in originals.items():
        new_text = prune_inbox_file(text, prune_keys)
        if new_text != text:
            rewrites[path] = new_text

    new_todo = fold_into_todo(todo_text, added, today=today)
    return new_todo, rewrites, added


def apply_fold(todo_path: Path, new_todo: str, rewrites: dict[Path, str | None]) -> None:
    _write_text(todo_path, new_todo)
    for path, new_text in rewrites.items():
        if new_text is None:
            path.unlink(missing_ok=True)
        else:
            _write_text(path, new_text)


def _entry_title(text: str) -> str:
    m = re.search(r"\*\*(.+?)\*\*", text)
    return m.group(1) if m else text


def find_done_matches(todo_text: str, needle: str) -> list[str]:
    """Return TODO bullets whose title or full text contains needle (case-insensitive)."""
    key = _normalize(needle)
    if not key:
        return []
    matches: list[str] = []
    for bullet in _parse_bullets(todo_text):
        hay = _normalize(_entry_title(bullet)) + "\n" + _normalize(bullet)
        if key in hay:
            matches.append(bullet)
    return matches


def apply_done(todo_path: Path, needle: str) -> tuple[str, list[str]]:
    """Delete uniquely matched TODO entry. Returns (status, matches)."""
    todo_text = _read_text(todo_path) if todo_path.exists() else ""
    matches = find_done_matches(todo_text, needle)
    if len(matches) != 1:
        return ("ambiguous" if matches else "missing"), matches

    target = matches[0]
    kept: list[str] = []
    removed = False
    for line in todo_text.splitlines():
        m = BULLET_RE.match(line)
        if not removed and m and m.group("text").strip() == target:
            removed = True
            continue
        kept.append(line)
    # Collapse extra blank lines left by deletion.
    collapsed: list[str] = []
    blank = 0
    for line in kept:
        if line.strip() == "":
            blank += 1
            if blank > 2:
                continue
        else:
            blank = 0
        collapsed.append(line)
    _write_text(todo_path, "\n".join(collapsed).rstrip("\n") + "\n")
    return "deleted", matches


def _git(*args: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )


def open_docs_pr(todo_path: Path, *, today: str, cwd: Path) -> int:
    """Create a docs-only PR containing the folded TODO (worktree-safe)."""
    import shutil
    import tempfile

    branch = f"docs/todo-fold-{today}"
    try:
        rel = str(todo_path.relative_to(cwd)).replace("\\", "/")
    except ValueError:
        rel = todo_path.name

    tmpdir = Path(tempfile.mkdtemp(prefix="todo-fold-"))
    wt = tmpdir / "wt"
    try:
        for cmd, run_cwd in ((["git", "worktree", "add", str(wt), "-b", branch, "HEAD"], cwd),):
            proc = subprocess.run(cmd, cwd=run_cwd, capture_output=True, text=True, check=False)
            if proc.returncode != 0:
                sys.stderr.write(proc.stdout + proc.stderr)
                return proc.returncode

        dest = wt / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(todo_path, dest)

        for cmd in (
            ["git", "add", "--", rel],
            ["git", "commit", "-m", f"docs: fold inbox into TODO ({today})"],
            ["git", "push", "-u", "origin", branch],
        ):
            proc = subprocess.run(cmd, cwd=wt, capture_output=True, text=True, check=False)
            if proc.returncode != 0:
                sys.stderr.write(proc.stdout + proc.stderr)
                return proc.returncode

        proc = subprocess.run(
            [
                "gh",
                "pr",
                "create",
                "--base",
                "main",
                "--head",
                branch,
                "--title",
                f"docs: fold inbox into TODO ({today})",
                "--body",
                "Automated TODO fold from `.scratch/inbox/` (docs-only).",
            ],
            cwd=wt,
            capture_output=True,
            text=True,
            check=False,
        )
        sys.stdout.write(proc.stdout)
        if proc.returncode != 0:
            sys.stderr.write(proc.stderr)
        return proc.returncode
    finally:
        subprocess.run(
            ["git", "worktree", "remove", "--force", str(wt)],
            cwd=cwd,
            capture_output=True,
            text=True,
            check=False,
        )
        shutil.rmtree(tmpdir, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--inbox",
        type=Path,
        default=DEFAULT_INBOX,
        help="Inbox directory (default: .scratch/inbox)",
    )
    parser.add_argument("--todo", type=Path, default=DEFAULT_TODO, help="TODO.md path")
    parser.add_argument(
        "--today", default=dt.date.today().isoformat(), help="Date for fold heading (YYYY-MM-DD)"
    )
    parser.add_argument("--dry-run", action="store_true", help="Show what would change")
    parser.add_argument(
        "--pr", action="store_true", help="Open a docs-only PR with the folded TODO"
    )
    parser.add_argument(
        "--done",
        metavar="TEXT",
        help="Delete the uniquely matching TODO entry (title/substring match; errors on 0 or >1 matches)",
    )
    args = parser.parse_args(argv)

    inbox = args.inbox if args.inbox.is_absolute() else (ROOT / args.inbox)
    todo = args.todo if args.todo.is_absolute() else (ROOT / args.todo)

    if args.done:
        status, matches = apply_done(todo, args.done)
        if status == "deleted":
            print("todo-done: removed 1 entry")
            print(f"  - {_entry_title(matches[0])}")
            return 0
        if status == "ambiguous":
            sys.stderr.write(
                f"todo-done: {len(matches)} entries match {args.done!r}; be more specific\n"
            )
            for m in matches:
                sys.stderr.write(f"  - {_entry_title(m)}\n")
            return 1
        sys.stderr.write(f"todo-done: no TODO entry matches {args.done!r}\n")
        return 1

    new_todo, rewrites, added = plan_fold(inbox, todo, today=args.today)

    old_todo = _read_text(todo) if todo.exists() else ""
    todo_changed = new_todo != old_todo
    if not todo_changed and not rewrites:
        print("todo-fold: nothing to fold (idempotent no-op)")
        return 0

    print(f"todo-fold: +{len(added)} bullet(s), {len(rewrites)} inbox file(s) pruned")
    for b in added:
        print(f"  + {b[:120]}")
    for path, new_text in rewrites.items():
        action = "delete" if new_text is None else "prune"
        try:
            rel = path.relative_to(ROOT).as_posix()
        except ValueError:
            rel = str(path)
        print(f"  {action}: {rel}")

    if args.dry_run:
        return 0

    apply_fold(todo, new_todo, rewrites)

    if args.pr:
        return open_docs_pr(todo, today=args.today, cwd=ROOT)
    return 0


if __name__ == "__main__":
    sys.exit(main())
