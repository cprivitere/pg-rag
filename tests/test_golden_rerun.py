"""`scripts/golden_rerun.py` selection filters (`--selection list` / `flaky`).

contract: both filters report only ids that still have a golden file —
`data/golden/history.jsonl` is append-only and `FLAKY.txt` outlives deletions,
so a deleted id must not read (or print) as flaky; history tests use tmp paths
only (TEST_CONTRACTS L6). `--type` accepts a comma-separated subset of the
golden types, which is how `mise golden-type recipe entity` runs both types in
one plain `uv run` task (no PowerShell loop).
"""

import sys
from types import SimpleNamespace

import pytest

import scripts.golden_rerun as golden_rerun


def test_audit_rows_skips_ids_without_a_golden_file(tmp_path, monkeypatch):
    monkeypatch.setattr(golden_rerun, "GOLDEN_DIR", tmp_path)
    (tmp_path / "kept.json").write_text("{}", encoding="utf8")
    history = [
        {"id": "kept", "missing": True, "ts": "2026-01-01T00:00:00+00:00"},
        {"id": "deleted", "missing": True, "ts": "2026-01-02T00:00:00+00:00"},
    ]
    assert [row[0] for row in golden_rerun.audit_rows(history)] == ["kept"]


def test_flaky_ids_skips_ids_without_a_golden_file(tmp_path, monkeypatch):
    monkeypatch.setattr(golden_rerun, "GOLDEN_DIR", tmp_path)
    (tmp_path / "kept.json").write_text("{}", encoding="utf8")
    manual = tmp_path / "FLAKY.txt"
    manual.write_text("deleted\n", encoding="utf8")
    history = [
        {"id": "kept", "missing": True, "ts": "2026-01-01T00:00:00+00:00"},
        {"id": "deleted", "missing": True, "ts": "2026-01-02T00:00:00+00:00"},
    ]
    ids = golden_rerun.flaky_ids(history, manual_file=manual, explicit_manual=True)
    assert ids == ["kept"]


def test_type_filter_accepts_comma_separated_types():
    args = SimpleNamespace(type=golden_rerun._parse_types(" recipe, entity "), max_facts=None)
    assert golden_rerun._matches({"type": "recipe", "facts": []}, args)
    assert golden_rerun._matches({"type": "entity", "facts": []}, args)
    assert not golden_rerun._matches({"type": "general", "facts": []}, args)
    with pytest.raises(ValueError, match="unknown --type"):
        golden_rerun._parse_types("recipe,bogus")
    with pytest.raises(ValueError, match="unknown --type"):
        golden_rerun._parse_types(" , ")


def test_cli_rejects_empty_or_unknown_type(monkeypatch):
    """`--type ""` / `--type bogus` must be a parser error (exit 2), not a
    silent zero-golden run — `if args.type:` would let the empty string through
    and `type in ""` matches nothing."""
    for raw in ("", "bogus"):
        monkeypatch.setattr(sys, "argv", ["golden_rerun.py", "--selection", "list", "--type", raw])
        with pytest.raises(SystemExit) as exc:
            golden_rerun.main()
        assert exc.value.code == 2
