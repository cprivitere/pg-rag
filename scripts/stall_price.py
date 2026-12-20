"""Deterministic stall-pricing report: inventory + per-item comps from the store.

No LLM, no N+1 tool-loop planning. Uses the same player_state oracle as the
agentic `stall_inventory` / `stall` tools.

Run: uv run python scripts/stall_price.py   (mise stall-price)
"""

from __future__ import annotations

import argparse
import json
import re
import sys

from pgrag.agentic.store import DEFAULT_DB_PATH, refresh_store
from pgrag.agentic.tools import execute_tool

try:
    from scripts.pull_glogger import pull as pull_glogger
    from scripts.pull_session import pull as pull_session
except ModuleNotFoundError:
    from pull_glogger import pull as pull_glogger
    from pull_session import pull as pull_session

_LISTED_RE = re.compile(r"^  (?P<name>.+) x(?P<qty>\d+) @ (?P<tiers>.+) each(?P<suffix>.*)$")
_UNPRICED_RE = re.compile(r"^  (?P<name>.+) x(?P<qty>\d+) \((?P<reason>[^)]+)\)$")


def _run_pull(*, glogger_db: str | None, session_dir: str | None, pull_session_logs: bool) -> int:
    rc = pull_glogger(db=glogger_db)
    if rc != 0:
        return rc
    if pull_session_logs:
        rc = pull_session(session_dir=session_dir)
        if rc != 0:
            print("[pull] session pull failed; continuing with glogger data only", file=sys.stderr)
    return 0


def _parse_inventory(text: str) -> tuple[list[dict], list[dict], str | None]:
    """Return (listed, unpriced, error)."""
    if (
        (
            text.startswith("player_state error:")
            or text.startswith("No stall data")
            or text.startswith("No session data")
            or text.startswith("No stall inventory events")
            or text.startswith("Multiple ")
        )
        and "CURRENTLY LISTED" not in text
        and "UNPRICED" not in text
    ):
        return [], [], text
    listed: list[dict] = []
    unpriced: list[dict] = []
    section = None
    for line in text.splitlines():
        if line.startswith("CURRENTLY LISTED"):
            section = "listed"
            continue
        if line.startswith("UNPRICED"):
            section = "unpriced"
            continue
        if not line.startswith("  "):
            continue
        m = _LISTED_RE.match(line)
        if m and section == "listed":
            listed.append(
                {
                    "name": m.group("name"),
                    "qty": int(m.group("qty")),
                    "tiers": m.group("tiers"),
                    "suffix": m.group("suffix").strip(),
                    "line": line.strip(),
                }
            )
            continue
        m = _UNPRICED_RE.match(line)
        if m and section == "unpriced":
            unpriced.append(
                {
                    "name": m.group("name"),
                    "qty": int(m.group("qty")),
                    "reason": m.group("reason"),
                    "line": line.strip(),
                }
            )
    return listed, unpriced, None


def _comps(store: str, item: str, character: str | None) -> str:
    args: dict = {"section": "stall", "query": item}
    if character:
        args["character"] = character
    return execute_tool(store, "player_state", args)


def _inventory(store: str, character: str | None) -> str:
    args: dict = {"section": "stall_inventory"}
    if character:
        args["character"] = character
    return execute_tool(store, "player_state", args)


def _report_md(
    store: str, character: str | None, inv_text: str, listed: list[dict], unpriced: list[dict]
) -> str:
    out: list[str] = []
    out.append("# Stall pricing report")
    out.append("")
    out.append("Source: store player_state (stall_inventory + stall comps). No LLM.")
    out.append("")
    out.append("## Current inventory")
    out.append("")
    out.append("```text")
    out.append(inv_text)
    out.append("```")
    out.append("")

    if listed:
        out.append(f"## Listed comps ({len(listed)})")
        out.append("")
        for item in listed:
            out.append(f"### {item['name']}")
            out.append("")
            out.append(f"- listed: {item['line']}")
            comps = _comps(store, item["name"], character)
            out.append("")
            out.append("```text")
            out.append(comps)
            out.append("```")
            out.append("")

    if unpriced:
        out.append(f"## Unpriced comps ({len(unpriced)})")
        out.append("")
        for item in unpriced:
            out.append(f"### {item['name']}")
            out.append("")
            out.append(f"- listed: {item['line']}")
            comps = _comps(store, item["name"], character)
            out.append("")
            out.append("```text")
            out.append(comps)
            out.append("```")
            out.append("")

    if not listed and not unpriced:
        out.append("No in-stock items parsed from inventory.")
        out.append("")

    return "\n".join(out)


def _report_json(
    store: str, character: str | None, inv_text: str, listed: list[dict], unpriced: list[dict]
) -> str:
    def enrich(items: list[dict]) -> list[dict]:
        rows = []
        for item in items:
            rows.append({**item, "comps": _comps(store, item["name"], character)})
        return rows

    return json.dumps(
        {
            "inventory_raw": inv_text,
            "listed": enrich(listed),
            "unpriced": enrich(unpriced),
        },
        indent=2,
        ensure_ascii=False,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Deterministic stall pricing report (no LLM).")
    parser.add_argument("--db", default=DEFAULT_DB_PATH, help="store path")
    parser.add_argument(
        "--character", default=None, help="character/owner (when store has multiple)"
    )
    parser.add_argument("--query", default=None, help="limit inventory to items matching this name")
    parser.add_argument("--json", action="store_true", help="emit JSON instead of Markdown")
    parser.add_argument(
        "--no-sync", action="store_true", help="skip glogger/session refresh before reading"
    )
    parser.add_argument(
        "--no-pull", action="store_true", help="skip remote pulls (glogger + session logs)"
    )
    parser.add_argument(
        "--no-pull-session", action="store_true", help="skip session-log pull (still pulls glogger)"
    )
    parser.add_argument(
        "--session-dir",
        default=None,
        help="session dir (default: PGRAG_SESSION_DIR / platform default)",
    )
    parser.add_argument(
        "--glogger-db",
        default=None,
        help="glogger DB path (default: PGRAG_GLOGGER_DB / landing / platform default)",
    )
    parser.add_argument(
        "--allow-missing-source",
        action="store_true",
        help="do not fail when pull/sync source is missing",
    )
    args = parser.parse_args()

    if not args.no_pull:
        rc = _run_pull(
            glogger_db=args.glogger_db,
            session_dir=args.session_dir,
            pull_session_logs=not args.no_pull_session,
        )
        if rc != 0 and not args.allow_missing_source:
            return rc

    if not args.no_sync:
        refresh_store(args.db, skip=False, session_dir=args.session_dir, glogger_db=args.glogger_db)

    inv_args: dict = {"section": "stall_inventory"}
    if args.character:
        inv_args["character"] = args.character
    if args.query:
        inv_args["query"] = args.query
    inv_text = execute_tool(args.db, "player_state", inv_args)

    listed, unpriced, err = _parse_inventory(inv_text)
    if err:
        print(err, file=sys.stderr)
        return 1

    if args.json:
        print(_report_json(args.db, args.character, inv_text, listed, unpriced))
    else:
        print(_report_md(args.db, args.character, inv_text, listed, unpriced))
    return 0


if __name__ == "__main__":
    sys.exit(main())
