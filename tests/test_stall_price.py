"""Contracts for the Linux-side glogger landing path + deterministic stall pricing.

Covers: glogger/session path resolution (env > landing > platform default),
sync_glogger loud-missing behavior, and the stall-price report (inventory +
per-item comps, no LLM) against a fixture store.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from datetime import UTC, datetime, timedelta

import pytest

from pgrag.agentic import glogger
from pgrag.agentic.store import _SCHEMA, resolve_session_dir
from scripts import stall_price, sync_glogger


@pytest.fixture()
def store_db(tmp_path):
    db = tmp_path / "store.db"
    conn = sqlite3.connect(db)
    conn.executescript(_SCHEMA)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS stall_events (
            id INTEGER PRIMARY KEY, event_timestamp TEXT, event_at TEXT,
            log_timestamp TEXT, log_title TEXT, action TEXT, player TEXT,
            owner TEXT, item TEXT, quantity INTEGER, price_unit REAL,
            price_total REAL, raw_message TEXT, entry_index INTEGER,
            ignored INTEGER, created_at TEXT
        )
        """
    )
    # Minimal data for stall_inventory + stall comps.
    now = datetime.now(UTC)
    bought_at = (now - timedelta(days=10)).strftime("%Y-%m-%d %H:%M:%S")
    visible_at = (now - timedelta(days=9)).strftime("%Y-%m-%d %H:%M:%S")
    conn.execute(
        "INSERT INTO char_reports (character, server, ts, report) VALUES (?,?,?,?)",
        (
            "TwinkleofToes",
            "D",
            bought_at,
            json.dumps({"Character": "TwinkleofToes"}),
        ),
    )
    conn.execute(
        "INSERT INTO stall_events VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            1,
            bought_at,
            bought_at,
            None,
            None,
            "bought",
            "BuyerA",
            "TwinkleofToes",
            "Magic Sand",
            2,
            8000.0,
            16000,
            "raw",
            0,
            0,
            bought_at,
        ),
    )
    conn.execute(
        "INSERT INTO stall_events VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            2,
            visible_at,
            visible_at,
            None,
            None,
            "visible",
            None,
            "TwinkleofToes",
            "Magic Sand",
            3,
            8000.0,
            24000,
            "raw",
            1,
            0,
            visible_at,
        ),
    )
    conn.execute(
        "INSERT INTO items (code, name, internal_name, keywords, description, value, stack, equip_slot, skill_reqs, effect_descs, bestow_recipes, raw)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (100, "Magic Sand", "MagicSand", "", "", 0, 99, "", "", "", "", "{}"),
    )
    conn.commit()
    conn.close()
    return db


def test_resolve_glogger_db_prefers_explicit(tmp_path, monkeypatch):
    explicit = tmp_path / "explicit.db"
    monkeypatch.setenv("PGRAG_GLOGGER_DB", str(tmp_path / "env.db"))
    path, is_explicit = glogger.resolve_glogger_db(explicit)
    assert path == explicit
    assert is_explicit is True


def test_resolve_glogger_db_env_over_landing_and_default(tmp_path, monkeypatch):
    env_db = tmp_path / "env.db"
    landing = tmp_path / "landing.db"
    landing.write_bytes(b"")
    monkeypatch.setenv("PGRAG_GLOGGER_DB", str(env_db))
    monkeypatch.setattr(glogger, "DEFAULT_GLOGGER_LANDING", landing)
    path, is_explicit = glogger.resolve_glogger_db(None)
    assert path == env_db
    assert is_explicit is True


def test_resolve_glogger_db_landing_when_present(tmp_path, monkeypatch):
    landing = tmp_path / "landing.db"
    landing.write_bytes(b"")
    monkeypatch.delenv("PGRAG_GLOGGER_DB", raising=False)
    monkeypatch.setattr(glogger, "DEFAULT_GLOGGER_LANDING", landing)
    monkeypatch.setattr(glogger, "DEFAULT_GLOGGER_DB", tmp_path / "no-default.db")
    path, is_explicit = glogger.resolve_glogger_db(None)
    assert path == landing
    assert is_explicit is True


def test_resolve_glogger_db_platform_default_wins_over_landing(tmp_path, monkeypatch):
    landing = tmp_path / "landing.db"
    landing.write_bytes(b"")
    default = tmp_path / "default.db"
    default.write_bytes(b"")
    monkeypatch.delenv("PGRAG_GLOGGER_DB", raising=False)
    monkeypatch.setattr(glogger, "DEFAULT_GLOGGER_LANDING", landing)
    monkeypatch.setattr(glogger, "DEFAULT_GLOGGER_DB", default)
    path, is_explicit = glogger.resolve_glogger_db(None)
    assert path == default
    assert is_explicit is False


def test_resolve_glogger_db_platform_default_when_no_override(tmp_path, monkeypatch):
    monkeypatch.delenv("PGRAG_GLOGGER_DB", raising=False)
    monkeypatch.setattr(glogger, "DEFAULT_GLOGGER_LANDING", tmp_path / "missing.db")
    monkeypatch.setattr(glogger, "DEFAULT_GLOGGER_DB", tmp_path / "also-missing.db")
    path, is_explicit = glogger.resolve_glogger_db(None)
    assert path == glogger.DEFAULT_GLOGGER_DB
    assert is_explicit is False


def test_resolve_glogger_db_missing_shipped_landing_env_falls_back_to_default(
    tmp_path, monkeypatch
):
    landing = tmp_path / "data" / "incoming" / "glogger.db"  # shipped landing path
    default = tmp_path / "default.db"
    default.write_bytes(b"")
    monkeypatch.setenv("PGRAG_GLOGGER_DB", str(landing))  # points at shipped landing
    monkeypatch.setattr(glogger, "DEFAULT_GLOGGER_LANDING", landing)
    monkeypatch.setattr(glogger, "DEFAULT_GLOGGER_DB", default)
    path, is_explicit = glogger.resolve_glogger_db(None)
    assert path == default
    assert is_explicit is False


def test_resolve_glogger_db_custom_env_sharing_suffix_not_treated_as_shipped(tmp_path, monkeypatch):
    landing = tmp_path / "data" / "incoming" / "glogger.db"
    custom = tmp_path / "Xdata" / "incoming" / "glogger.db"  # shares suffix, different path
    default = tmp_path / "default.db"
    default.write_bytes(b"")
    monkeypatch.setenv("PGRAG_GLOGGER_DB", str(custom))
    monkeypatch.setattr(glogger, "DEFAULT_GLOGGER_LANDING", landing)
    monkeypatch.setattr(glogger, "DEFAULT_GLOGGER_DB", default)
    path, is_explicit = glogger.resolve_glogger_db(None)
    assert path == custom
    assert is_explicit is True


def test_resolve_session_dir_precedence(tmp_path, monkeypatch):
    explicit = tmp_path / "explicit-session"
    env_dir = tmp_path / "env-session"
    monkeypatch.setenv("PGRAG_SESSION_DIR", str(env_dir))
    assert resolve_session_dir(explicit) == explicit
    assert resolve_session_dir(None) == env_dir
    monkeypatch.delenv("PGRAG_SESSION_DIR", raising=False)
    monkeypatch.setattr("pgrag.agentic.store.DEFAULT_SESSION_LANDING", tmp_path / "no-landing")
    monkeypatch.setattr("pgrag.agentic.store.DEFAULT_SESSION_DIR", tmp_path / "no-default")
    resolved = resolve_session_dir(None)
    assert resolved == tmp_path / "no-default"


def test_resolve_session_dir_landing_when_present(tmp_path, monkeypatch):
    landing = tmp_path / "session"
    landing.mkdir()
    monkeypatch.delenv("PGRAG_SESSION_DIR", raising=False)
    monkeypatch.setattr("pgrag.agentic.store.DEFAULT_SESSION_LANDING", landing)
    monkeypatch.setattr("pgrag.agentic.store.DEFAULT_SESSION_DIR", tmp_path / "no-default")
    assert resolve_session_dir(None) == landing


def test_resolve_session_dir_default_wins_over_landing(tmp_path, monkeypatch):
    landing = tmp_path / "landing"
    landing.mkdir()
    default = tmp_path / "default"
    default.mkdir()
    monkeypatch.delenv("PGRAG_SESSION_DIR", raising=False)
    monkeypatch.setattr("pgrag.agentic.store.DEFAULT_SESSION_LANDING", landing)
    monkeypatch.setattr("pgrag.agentic.store.DEFAULT_SESSION_DIR", default)
    assert resolve_session_dir(None) == default


def test_resolve_session_dir_missing_shipped_landing_env_falls_back_to_default(
    tmp_path, monkeypatch
):
    landing = tmp_path / "data" / "incoming" / "session"
    default = tmp_path / "default"
    default.mkdir()
    monkeypatch.setenv("PGRAG_SESSION_DIR", str(landing))
    monkeypatch.setattr("pgrag.agentic.store.DEFAULT_SESSION_LANDING", landing)
    monkeypatch.setattr("pgrag.agentic.store.DEFAULT_SESSION_DIR", default)
    assert resolve_session_dir(None) == default


def test_resolve_session_dir_custom_env_sharing_suffix_not_treated_as_shipped(
    tmp_path, monkeypatch
):
    landing = tmp_path / "data" / "incoming" / "session"
    custom = tmp_path / "Xdata" / "incoming" / "session"
    default = tmp_path / "default"
    default.mkdir()
    monkeypatch.setenv("PGRAG_SESSION_DIR", str(custom))
    monkeypatch.setattr("pgrag.agentic.store.DEFAULT_SESSION_LANDING", landing)
    monkeypatch.setattr("pgrag.agentic.store.DEFAULT_SESSION_DIR", default)
    assert resolve_session_dir(None) == custom


def test_sync_glogger_missing_source_exits_1(tmp_path, monkeypatch, capsys):
    store = tmp_path / "store.db"
    sqlite3.connect(store).close()
    missing = tmp_path / "missing.db"
    monkeypatch.setattr(
        "sys.argv", ["sync_glogger.py", "--db", str(store), "--glogger-db", str(missing)]
    )
    rc = sync_glogger.main()
    out = capsys.readouterr().out
    assert rc == 1
    assert "source missing" in out
    assert str(missing) in out


def test_sync_glogger_missing_source_allow_missing_exits_0(tmp_path, monkeypatch, capsys):
    store = tmp_path / "store.db"
    sqlite3.connect(store).close()
    missing = tmp_path / "missing.db"
    monkeypatch.setattr(
        "sys.argv",
        ["sync_glogger.py", "--db", str(store), "--glogger-db", str(missing), "--allow-missing"],
    )
    rc = sync_glogger.main()
    out = capsys.readouterr().out
    assert rc == 0
    assert "source missing" in out


def test_parse_inventory_extracts_listed_and_unpriced():
    text = """YOUR OWN stall inventory right now (baseline-seeded tier replay, 100-day ledger window — not a market sample):
CURRENTLY LISTED (2 items):
  Magic Sand x4 @ 1@8000 each (+3 unpriced)
  Fairy Iceheart x2 @ 1@3000, 1@7000 each
UNPRICED — needs pricing (1 item):
  Woe Coin x2 (added, never priced)
"""
    listed, unpriced, err = stall_price._parse_inventory(text)
    assert err is None
    assert [x["name"] for x in listed] == ["Magic Sand", "Fairy Iceheart"]
    assert listed[0]["qty"] == 4
    assert "8000" in listed[0]["tiers"]
    assert unpriced == [
        {
            "name": "Woe Coin",
            "qty": 2,
            "reason": "added, never priced",
            "line": "Woe Coin x2 (added, never priced)",
        }
    ]


def test_stall_price_report_contains_inventory_and_comps(store_db, monkeypatch, capsys):
    # Avoid touching real session/glogger; the fixture store already has the data.
    monkeypatch.setattr(
        "sys.argv",
        ["stall_price.py", "--db", str(store_db), "--no-sync", "--no-pull"],
    )
    rc = stall_price.main()
    out = capsys.readouterr().out
    assert rc == 0
    assert "# Stall pricing report" in out
    assert "Magic Sand" in out
    # Per-item comp section is present (listed or unpriced, depending on replay).
    assert "## Listed comps" in out or "## Unpriced comps" in out
    assert "YOUR OWN stall" in out


def test_stall_price_json_output(store_db, monkeypatch, capsys):
    monkeypatch.setattr(
        "sys.argv",
        ["stall_price.py", "--db", str(store_db), "--no-sync", "--no-pull", "--json"],
    )
    rc = stall_price.main()
    out = capsys.readouterr().out
    assert rc == 0
    payload = json.loads(out)
    names = [x["name"] for x in payload["listed"]] + [x["name"] for x in payload["unpriced"]]
    assert "Magic Sand" in names
    all_comps = [x["comps"] for x in payload["listed"] + payload["unpriced"]]
    assert any("Magic Sand" in c for c in all_comps)


def test_pull_glogger_no_config_missing_target_fails(tmp_path, monkeypatch, capsys):
    from scripts import pull_glogger

    missing = tmp_path / "missing.db"
    monkeypatch.delenv("PGRAG_GLOGGER_PULL", raising=False)
    monkeypatch.delenv("PGRAG_GLOGGER_SSH_HOST", raising=False)
    monkeypatch.setenv("PGRAG_GLOGGER_DB", str(missing))
    monkeypatch.setattr("sys.argv", ["pull_glogger.py"])
    rc = pull_glogger.main()
    out = capsys.readouterr().out
    assert rc == 1
    assert "no pull configured" in out
    assert str(missing) in out


def test_pull_glogger_no_config_existing_target_is_noop(tmp_path, monkeypatch, capsys):
    from scripts import pull_glogger

    existing = tmp_path / "glogger.db"
    existing.write_bytes(b"db")
    monkeypatch.delenv("PGRAG_GLOGGER_PULL", raising=False)
    monkeypatch.delenv("PGRAG_GLOGGER_SSH_HOST", raising=False)
    monkeypatch.setenv("PGRAG_GLOGGER_DB", str(existing))
    monkeypatch.setattr("sys.argv", ["pull_glogger.py"])
    rc = pull_glogger.main()
    out = capsys.readouterr().out
    assert rc == 0
    assert "no pull configured" in out


def test_pull_glogger_custom_command_runs(tmp_path, monkeypatch, capsys):
    from scripts import pull_glogger

    target = tmp_path / "glogger.db"
    # A tiny script run through sys.executable works under both sh and cmd.exe;
    # an inline `python3 -c "open('C:\...')"` raised SyntaxError on Windows
    # (backslash escapes), so the suite only passed on the Linux host.
    helper = tmp_path / "make_snapshot.py"
    helper.write_text(
        "import pathlib, sys\npathlib.Path(sys.argv[1]).write_bytes(b'ok')\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("PGRAG_GLOGGER_DB", str(target))
    monkeypatch.delenv("PGRAG_GLOGGER_SSH_HOST", raising=False)
    monkeypatch.setenv("PGRAG_GLOGGER_PULL", f'"{sys.executable}" "{helper}" "{target}"')
    monkeypatch.setattr("sys.argv", ["pull_glogger.py"])
    rc = pull_glogger.main()
    out = capsys.readouterr().out
    assert rc == 0
    assert target.exists()
    assert "ready:" in out


def test_pull_session_no_config_missing_target_fails(tmp_path, monkeypatch, capsys):
    from scripts import pull_session

    missing = tmp_path / "missing-session"
    monkeypatch.delenv("PGRAG_SESSION_PULL", raising=False)
    monkeypatch.delenv("PGRAG_SESSION_SSH_HOST", raising=False)
    monkeypatch.delenv("PGRAG_GLOGGER_SSH_HOST", raising=False)
    monkeypatch.setenv("PGRAG_SESSION_DIR", str(missing))
    monkeypatch.setattr("sys.argv", ["pull_session.py"])
    rc = pull_session.main()
    out = capsys.readouterr().out
    assert rc == 1
    assert "no pull configured" in out


def test_pull_session_custom_command_runs(tmp_path, monkeypatch, capsys):
    from scripts import pull_session

    target = tmp_path / "session"
    chat = target / "ChatLogs"
    chat.mkdir(parents=True)
    (chat / "Chat-26-12-19.log").write_text("x\n", encoding="utf-8")
    monkeypatch.setenv("PGRAG_SESSION_DIR", str(target))
    monkeypatch.delenv("PGRAG_SESSION_SSH_HOST", raising=False)
    monkeypatch.delenv("PGRAG_GLOGGER_SSH_HOST", raising=False)
    # Portable no-op shell command (`true` is not a cmd.exe builtin); the
    # landing dir is pre-created above.
    monkeypatch.setenv("PGRAG_SESSION_PULL", f'"{sys.executable}" -c pass')
    monkeypatch.setattr("sys.argv", ["pull_session.py"])
    rc = pull_session.main()
    out = capsys.readouterr().out
    assert rc == 0
    assert "ready:" in out
    assert "1 logs" in out
