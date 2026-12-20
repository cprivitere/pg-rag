"""Pull the glogger DB snapshot to the local landing path.

Built-in mode (Linux -> Windows over SSH/Tailscale): set PGRAG_GLOGGER_SSH_HOST
(and optionally PGRAG_GLOGGER_REMOTE_DB) and this script pulls a consistent
glogger snapshot to the resolved local landing path.

Default strategy: remote `sqlite3 ... ".backup ..."` (consistent, single file),
fallback to copying db+wal+shm. Requires sqlite3 on the Windows box for the
snapshot path.

Override mode: set PGRAG_GLOGGER_PULL to a shell command that produces the
landing file yourself.

Run: uv run python scripts/pull_glogger.py   (mise pull-glogger)
"""

from __future__ import annotations

import argparse
import os
import shlex
import subprocess
import sys
from pathlib import Path

from pgrag.agentic.glogger import DEFAULT_GLOGGER_DB, resolve_glogger_db

# Windows home-relative default (works with Windows OpenSSH scp).
DEFAULT_REMOTE_DB = "AppData/Roaming/glogger.Release/glogger.db"


def _run(cmd: list[str]) -> subprocess.CompletedProcess:
    print(f"[pull-glogger] $ {shlex.join(cmd)}")
    return subprocess.run(cmd)


def _remote_src(remote_db: str) -> str:
    """Windows-side sqlite3 path for the source DB."""
    if remote_db == DEFAULT_REMOTE_DB:
        return r"%APPDATA%\glogger.Release\glogger.db"
    if len(remote_db) >= 2 and remote_db[1] == ":":
        return remote_db.replace("/", "\\")
    if remote_db.startswith("\\\\"):
        return remote_db
    # Home-relative path.
    return "%USERPROFILE%\\" + remote_db.replace("/", "\\")


def _pull_via_snapshot(host: str, remote_db: str, target: Path) -> int:
    """Consistent single-file snapshot via remote sqlite3 .backup."""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_name = "glogger-pg-rag-snapshot.db"
    src = _remote_src(remote_db)
    backup_cmd = 'sqlite3 "' + src + '" ".backup %USERPROFILE%\\' + tmp_name + '"'
    backup = _run(["ssh", host, "cmd", "/c", backup_cmd])
    if backup.returncode != 0:
        print(f"[pull-glogger] remote sqlite3 backup failed (exit {backup.returncode})")
        return backup.returncode

    fetched = _run(["scp", "-T", f"{host}:{tmp_name}", str(target)])
    # Best-effort cleanup of remote temp file.
    _run(["ssh", host, "cmd", "/c", f"del /q %USERPROFILE%\\{tmp_name}"])
    if fetched.returncode != 0:
        print(f"[pull-glogger] scp snapshot failed (exit {fetched.returncode})")
        return fetched.returncode
    # Snapshot is a single consistent file; stale WAL/SHM would be misleading.
    for suffix in ("-wal", "-shm"):
        stale = Path(str(target) + suffix)
        if stale.exists():
            stale.unlink()
    return 0


def _pull_via_scp(host: str, remote_db: str, target: Path) -> int:
    """Fallback: copy db+wal+shm (not atomic, but ingest tolerates WAL)."""
    target.parent.mkdir(parents=True, exist_ok=True)
    required = _run(["scp", "-T", f"{host}:{remote_db}", str(target)])
    if required.returncode != 0:
        print(f"[pull-glogger] scp failed (exit {required.returncode})")
        return required.returncode

    for suffix in ("-wal", "-shm"):
        proc = _run(["scp", "-T", f"{host}:{remote_db}{suffix}", str(target) + suffix])
        if proc.returncode != 0:
            stale = Path(str(target) + suffix)
            if stale.exists():
                stale.unlink()
            print(f"[pull-glogger] note: no {suffix} copied (ok if absent)")
    return 0


def _pull_builtin(host: str, remote_db: str, target: Path, *, mode: str) -> int:
    if mode == "copy":
        return _pull_via_scp(host, remote_db, target)
    if mode == "snapshot":
        return _pull_via_snapshot(host, remote_db, target)
    # auto: snapshot first, fall back to copy.
    rc = _pull_via_snapshot(host, remote_db, target)
    if rc == 0:
        return 0
    print("[pull-glogger] snapshot pull failed; falling back to db+wal copy")
    return _pull_via_scp(host, remote_db, target)


def pull(
    *,
    host: str | None = None,
    remote_db: str | None = None,
    db: str | Path | None = None,
    mode: str | None = None,
) -> int:
    """Pull glogger snapshot to the resolved landing path.

    Precedence: PGRAG_GLOGGER_PULL command > built-in ssh pull.
    Returns 0 on success/no-op-with-existing-file, nonzero on failure.
    """
    target, _explicit = resolve_glogger_db(db)
    pull_cmd = os.environ.get("PGRAG_GLOGGER_PULL", "").strip()
    host = (host or os.environ.get("PGRAG_GLOGGER_SSH_HOST", "")).strip()
    remote_db = (
        remote_db or os.environ.get("PGRAG_GLOGGER_REMOTE_DB", "")
    ).strip() or DEFAULT_REMOTE_DB
    mode = (mode or os.environ.get("PGRAG_GLOGGER_PULL_MODE", "")).strip().lower() or "auto"

    if pull_cmd:
        print(f"[pull-glogger] running PGRAG_GLOGGER_PULL: {pull_cmd}")
        proc = subprocess.run(pull_cmd, shell=True)
        if proc.returncode != 0:
            print(f"[pull-glogger] pull command failed (exit {proc.returncode})")
            return proc.returncode
    elif host:
        rc = _pull_builtin(host, remote_db, target, mode=mode)
        if rc != 0:
            return rc
    else:
        print(
            "[pull-glogger] no pull configured.\n"
            f"  local target: {target}\n"
            "  set PGRAG_GLOGGER_SSH_HOST=<tailscale/ssh host> for built-in pull\n"
            "  (optional) PGRAG_GLOGGER_REMOTE_DB=<remote path> "
            f"(default: {DEFAULT_REMOTE_DB})\n"
            "  (optional) PGRAG_GLOGGER_PULL_MODE=snapshot|copy|auto (default: auto)\n"
            "  or set PGRAG_GLOGGER_PULL to a custom shell command.\n"
            f"  Windows source default: {DEFAULT_GLOGGER_DB}"
        )
        return 0 if target.exists() else 1

    if not target.exists():
        print(
            f"[pull-glogger] pull finished but glogger DB not found at {target}\n"
            "  make sure the pull lands the snapshot at that path"
        )
        return 1

    size = target.stat().st_size
    print(f"[pull-glogger] ready: {target} ({size:,} bytes)")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Pull glogger DB snapshot to local landing path.")
    parser.add_argument(
        "--host", default=None, help="SSH/SCP host (default: PGRAG_GLOGGER_SSH_HOST)"
    )
    parser.add_argument(
        "--remote-db",
        default=None,
        help=f"remote glogger DB path (default: PGRAG_GLOGGER_REMOTE_DB / {DEFAULT_REMOTE_DB})",
    )
    parser.add_argument(
        "--db", default=None, help="local landing path (default: PGRAG_GLOGGER_DB / landing)"
    )
    parser.add_argument(
        "--mode",
        choices=["auto", "snapshot", "copy"],
        default=None,
        help="pull mode (default: PGRAG_GLOGGER_PULL_MODE / auto)",
    )
    args = parser.parse_args()
    return pull(host=args.host, remote_db=args.remote_db, db=args.db, mode=args.mode)


if __name__ == "__main__":
    sys.exit(main())
