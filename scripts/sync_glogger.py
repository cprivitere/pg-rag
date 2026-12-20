"""Sync only the glogger play-history tables into an existing store.

Thin wrapper over pgrag.agentic.glogger.ingest_glogger + glogger_indexes:
opens data/sqlite_gorgon.db, WAL-safe copies the live glogger DB, replays
incremental event rows and re-copies state/baseline tables, commits. No
session parsing, no corpus rebuild — seconds, not minutes.

Run: uv run python scripts/sync_glogger.py   (mise sync-glogger)
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
import time
from pathlib import Path

from pgrag.agentic.glogger import glogger_indexes, ingest_glogger, resolve_glogger_db
from pgrag.agentic.store import DEFAULT_DB_PATH


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync glogger tables into the store.")
    parser.add_argument("--db", default=DEFAULT_DB_PATH, help="store path")
    parser.add_argument(
        "--glogger-db",
        default=None,
        help="glogger sqlite path (default: PGRAG_GLOGGER_DB / landing / platform default)",
    )
    parser.add_argument(
        "--allow-missing",
        action="store_true",
        help="exit 0 when the source DB is missing (legacy behavior)",
    )
    args = parser.parse_args()

    db_path = Path(args.db)
    if not db_path.exists():
        print(f"Store not found at {db_path}; run `mise sql-store` first.")
        return 1

    glogger_db, _explicit = resolve_glogger_db(args.glogger_db)
    if not glogger_db.exists():
        msg = f"[sync-glogger] source missing ({glogger_db}); store unchanged."
        print(msg)
        return 0 if args.allow_missing else 1

    start = time.time()
    conn = sqlite3.connect(db_path)
    try:
        counts = ingest_glogger(conn, glogger_db)
        glogger_indexes(conn)
        conn.commit()
    finally:
        conn.close()
    elapsed = time.time() - start
    changed = {
        t: n for t, n in counts.items() if n and t != "glogger_snapshots" and not t.endswith("_wm")
    }
    # `ingest_glogger` no-ops ({}) on an unreadable source.
    if not counts:
        print(f"[sync-glogger] source unreadable or empty ({glogger_db}); store unchanged.")
        return 1
    if changed:
        print(f"[sync-glogger] refreshed in {elapsed:.1f}s: {changed}")
    else:
        print(f"[sync-glogger] no new rows in {elapsed:.1f}s; store unchanged.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
