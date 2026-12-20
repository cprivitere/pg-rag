"""Pull Project Gorgon session ChatLogs to the local landing path.

Built-in mode (Linux -> Windows over SSH/Tailscale): set PGRAG_SESSION_SSH_HOST
(or PGRAG_GLOGGER_SSH_HOST) and this script streams the remote ChatLogs dir to
the resolved local session dir via tar-over-ssh.

Override mode: set PGRAG_SESSION_PULL to a shell command that produces the
landing dir yourself.

Run: uv run python scripts/pull_session.py   (mise pull-session)
"""

from __future__ import annotations

import argparse
import os
import shlex
import subprocess
import sys
from pathlib import Path

from pgrag.agentic.store import DEFAULT_SESSION_DIR, resolve_session_dir

# Windows home-relative default (works with Windows OpenSSH / tar).
DEFAULT_REMOTE_SESSION_DIR = "AppData/LocalLow/Elder Game/Project Gorgon"


def _run(cmd: list[str]) -> subprocess.CompletedProcess:
    print(f"[pull-session] $ {shlex.join(cmd)}")
    return subprocess.run(cmd)


def _pull_via_tar(host: str, remote_dir: str, target: Path) -> int:
    """Stream ChatLogs over ssh+tar (fast for many small files)."""
    target.mkdir(parents=True, exist_ok=True)
    # Single remote command string so the remote shell preserves quoting.
    remote_tar = f'tar -cf - -C "{remote_dir}" ChatLogs'
    remote_cmd = ["ssh", host, remote_tar]
    local_cmd = ["tar", "-xf", "-", "-C", str(target)]
    print(f"[pull-session] $ {shlex.join(remote_cmd)} | {shlex.join(local_cmd)}")
    remote = subprocess.Popen(remote_cmd, stdout=subprocess.PIPE)
    try:
        local = subprocess.run(local_cmd, stdin=remote.stdout, check=False)
    finally:
        if remote.stdout is not None:
            remote.stdout.close()
    remote_rc = remote.wait()
    if remote_rc != 0:
        print(f"[pull-session] remote tar failed (exit {remote_rc})")
        return remote_rc
    if local.returncode != 0:
        print(f"[pull-session] local tar extract failed (exit {local.returncode})")
        return local.returncode
    return 0


def pull(
    *,
    host: str | None = None,
    remote_dir: str | None = None,
    session_dir: str | Path | None = None,
) -> int:
    """Pull session ChatLogs to the resolved local session dir.

    Precedence: PGRAG_SESSION_PULL command > built-in tar-over-ssh.
    Returns 0 on success/no-op-with-existing-dir, nonzero on failure.
    """
    target = resolve_session_dir(session_dir)
    pull_cmd = os.environ.get("PGRAG_SESSION_PULL", "").strip()
    host = (
        host
        or os.environ.get("PGRAG_SESSION_SSH_HOST", "")
        or os.environ.get("PGRAG_GLOGGER_SSH_HOST", "")
    ).strip()
    remote_dir = (
        remote_dir or os.environ.get("PGRAG_SESSION_REMOTE_DIR", "")
    ).strip() or DEFAULT_REMOTE_SESSION_DIR

    if pull_cmd:
        print(f"[pull-session] running PGRAG_SESSION_PULL: {pull_cmd}")
        proc = subprocess.run(pull_cmd, shell=True)
        if proc.returncode != 0:
            print(f"[pull-session] pull command failed (exit {proc.returncode})")
            return proc.returncode
    elif host:
        rc = _pull_via_tar(host, remote_dir, target)
        if rc != 0:
            return rc
    else:
        print(
            "[pull-session] no pull configured.\n"
            f"  local target: {target}\n"
            "  set PGRAG_SESSION_SSH_HOST=<tailscale/ssh host> for built-in pull\n"
            "  (falls back to PGRAG_GLOGGER_SSH_HOST; optional PGRAG_SESSION_REMOTE_DIR)\n"
            f"  default remote dir: {DEFAULT_REMOTE_SESSION_DIR}\n"
            "  or set PGRAG_SESSION_PULL to a custom shell command.\n"
            f"  Windows source default: {DEFAULT_SESSION_DIR}"
        )
        return 0 if target.exists() else 1

    chat_dir = target / "ChatLogs"
    if not chat_dir.exists():
        print(
            f"[pull-session] pull finished but ChatLogs not found at {chat_dir}\n"
            "  make sure the pull lands ChatLogs under the session dir"
        )
        return 1

    logs = list(chat_dir.glob("Chat-*.log"))
    total = sum(p.stat().st_size for p in logs)
    print(f"[pull-session] ready: {chat_dir} ({len(logs)} logs, {total:,} bytes)")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Pull Project Gorgon ChatLogs to local landing path."
    )
    parser.add_argument(
        "--host",
        default=None,
        help="SSH host (default: PGRAG_SESSION_SSH_HOST / PGRAG_GLOGGER_SSH_HOST)",
    )
    parser.add_argument(
        "--remote-dir",
        default=None,
        help=f"remote Project Gorgon dir (default: PGRAG_SESSION_REMOTE_DIR / {DEFAULT_REMOTE_SESSION_DIR})",
    )
    parser.add_argument(
        "--session-dir",
        default=None,
        help="local session dir (default: PGRAG_SESSION_DIR / landing)",
    )
    args = parser.parse_args()
    return pull(host=args.host, remote_dir=args.remote_dir, session_dir=args.session_dir)


if __name__ == "__main__":
    sys.exit(main())
