"""Ingest the glogger companion app's SQLite DB as a primary source.

glogger (../glogger-oddio, community fork) tails the game's log files live
and accumulates behavioral history that no raw artifact retains: gift/favor
deltas (Player.log rotates every session), stall sales (PlayerShopLog book
openings are point-in-time), loot/recipe/death history. Those tables are the
unique value; glogger's own CDN mirrors (items/recipes/abilities/npcs/
quests/skills/xp_tables) are deliberately SKIPPED — our CDN ingestion is
fresher and authoritative.

WAL safety: glogger is a live Tauri app holding the source DB open with a
-Wal file. We never open the source in place; we copy db+wal to a temp dir
first and read the copy (plain file copy is safe here: it captures a
point-in-time snapshot that SQLite recovers on open).

Watermarks: id-keyed source tables are INTEGER PRIMARY KEY AUTOINCREMENT —
ids are monotonic even across glogger's own deletes, so "id > watermark"
incremental appends are safe. Snapshot-keyed tables re-copy the LATEST
snapshot's rows only (completions/favor/vendor are per-snapshot states, not
event logs). Watermarks live in data/sqlite_state.json under "glogger".
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import tempfile
from pathlib import Path

from pgrag.agentic.store import MANIFEST_PATH

# The user's daily driver is the RELEASE build (glogger.Release appdata).
# A legacy Personal install (glogger.Personal, the old fork-local build) stays
# as fallback so the store never silently loses the glogger source.
DEFAULT_GLOGGER_DB = Path.home() / "AppData" / "Roaming" / "glogger.Release" / "glogger.db"
PERSONAL_GLOGGER_DB = Path.home() / "AppData" / "Roaming" / "glogger.Personal" / "glogger.db"
# Linux-side landing path for a snapshot pushed from the Windows game box.
DEFAULT_GLOGGER_LANDING = Path("data/incoming/glogger.db")


def resolve_glogger_db(explicit: str | Path | None = None) -> tuple[Path, bool]:
    """Resolve the glogger DB path.

    Returns ``(path, explicit)`` where *explicit* means the caller/env chose the
    path (no Personal-build fallback). Precedence: explicit arg > existing
    PGRAG_GLOGGER_DB env > existing platform default > existing landing path >
    landing/platform default as a target when nothing exists yet.

    A PGRAG_GLOGGER_DB env pointing at the shipped landing path but missing is
    treated as unset so a real local DB still wins on Windows.
    """
    if explicit is not None:
        return Path(explicit), True
    env = os.environ.get("PGRAG_GLOGGER_DB")
    env_path = Path(env) if env else None
    if env_path and not env_path.exists():
        try:
            shipped_default = env_path.resolve() == DEFAULT_GLOGGER_LANDING.resolve()
        except Exception:
            shipped_default = False
        if not shipped_default:
            # Also match absolute env pointing at the landing suffix (different cwd).
            try:
                p = env_path.as_posix().rstrip("/")
                s = DEFAULT_GLOGGER_LANDING.as_posix().rstrip("/")
                shipped_default = p == s or p.endswith("/" + s)
            except Exception:
                shipped_default = False
        if shipped_default:
            env_path = None

    if env_path and env_path.exists():
        return env_path, True
    if env_path:
        return env_path, True
    if DEFAULT_GLOGGER_DB.exists():
        return DEFAULT_GLOGGER_DB, False
    if DEFAULT_GLOGGER_LANDING.exists():
        return DEFAULT_GLOGGER_LANDING, True
    # Nothing local: use the landing path as a stable pull/sync target.
    if not DEFAULT_GLOGGER_DB.parent.exists():
        return DEFAULT_GLOGGER_LANDING, False
    return DEFAULT_GLOGGER_DB, False


# id-keyed event-log tables: copied incrementally by id > watermark.
# (source table, our PK is the source's id) — column sets are identical to
# the source's (minus nothing); glogger owns the schema, we mirror it.
_EVENT_TABLES = (
    "stall_events",
    "game_state_gift_log",
    "enemy_kills",
    "character_deaths",
    "character_resuscitations",
    "death_damage_sources",
    "item_transactions",
    "words_of_power",
    "corpse_extracts",
    "combat_wisdom_earns",
    "arena_matches",
    "arena_bets",
    "roulette_results",
    "player_messages",
    "hoplology_studies",
    "player_milking_log",
    "player_pooping_log",
    "survey_uses",
)

# Sheet mirrors: the readers (player_state summary/skills/currencies/quests/
# favor/abilities/items) were written against the game client's report JSON
# (char_reports + player_items keyed by (character, server, ts)). glogger captures the
# same exports verbatim — CharacterSheet in character_snapshots.raw_json,
# Storage in character_item_snapshots.raw_json — so the store mirrors the
# sheets from glogger instead of scanning the Reports dir. The parsed
# per-snapshot tables below are NOT ingested: they are lossy projections
# (levels/keys without the Abilities lists, no work-order distinction)
# while raw_json is the full sheet. Latest usable snapshot per (character,
# server) only: an unparseable newest falls back to the previous good one,
# a body whose Character disagrees with the row ('???' corrupt-export) is
# skipped, and only Report == "Storage" dumps expand Items into player_items.

# Chat-driven ledgers: append-only writer logs with no integer id, so no
# watermark is possible; they advance on chat-log scans with no new
# character_snapshots row, so the snapshot freshness gate cannot apply
# either. Small per-line event logs — unconditional full re-copy every sync
# (same DELETE + re-INSERT regime as the baselines):
#   favor_events       per DeltaFavor line (v91; v97 re-keys it per-occurrence
#                      via source_line_id, exact-copy table rebuild)
#   item_transactions  gains a nullable source_line_id in v96 (same identity
#                      scheme) — auto-mirrored by _ensure_mirrored's drift
#                      rebuild, no special handling here
#   chat_xp_awards     per-award XP identity + game_state_skills.xp_snapshot_at
#                      anchor (v101; out-of-order/same-second awards)
#   council_events     per-event wallet deltas (v103; currency_estimate keeps
#                      only a running anchor, so windowed wealth history lives
#                      here)
#   quest_accepts      per StartQuest accept (v104; the giver screen no longer
#                      names the quest, the [JSON:StartQuest] line does)
_LEDGER_TABLES = (
    "favor_events",
    "chat_xp_awards",
    "council_events",
    "quest_accepts",
)

# Live game-state tables glogger upserts in place (no history): full re-copy.
# game_state_inventory/equipment/mount are v68 additions in the Release build
# (live bag state, paper-doll appearance, mounted flag); game_state_skills
# tracks the live XP/level/tnl snapshot (xp_snapshot_at anchors chat_xp_awards).
_STATE_TABLES = (
    "game_state_favor",
    "game_state_npc_vendor",
    "game_state_storage",
    "game_state_inventory",
    "game_state_equipment",
    "game_state_mount",
    "game_state_skills",
)

# gourmand_eaten_foods: append-only foods log, no watermark id.
# (stall_price_observations died here in v86 — the OCR capture surface it
# fed was removed from glogger, so the table and its rows are unreachable
# ballast. It stays out of _FULL_TABLES and _RETIRED_TABLES purges the last
# mirrored copy so the store never serves dead rows as live intel.)
_FULL_TABLES = ("gourmand_eaten_foods",)

# stall_inventory_baseline: manual ground-truth rows (owner, item, qty, price,
# recorded_at) — the only record of counts the shop-log history no longer
# covers (scrolled-out added/visible lines, ProcessBook dark periods).
# Upserted in place per glogger's UNIQUE(owner, item); full re-copy like the
# state tables, never a watermark (ids mean nothing here).
_BASELINE_TABLES = ("stall_inventory_baseline",)

# Mutable/reference tables with no safe id watermark (or that mutate in place):
# unconditional full re-copy every sync, same DELETE + re-INSERT regime as the
# baselines. Small tables (sessions, almanacs, timers, reference, identity).
_LIVE_TABLES = (
    "currency_estimate",
    "game_state_currencies",
    "game_state_area",
    "game_state_active_skills",
    "game_state_guild",
    "game_state_recipes",
    "game_state_session",
    "game_state_strings",
    "game_state_weather",
    "game_state_moon",
    "game_state_attributes",
    "game_state_directed_goals",
    "game_state_effects",
    "game_state_teleportation",
    "game_state_combat",
    "farming_sessions",
    "farming_session_favors",
    "farming_session_items",
    "farming_session_kills",
    "farming_session_skills",
    "survey_sessions",
    "survey_types",
    "harvest_almanac",
    "garden_almanac",
    "game_state_books",
    "character_report_stats",
    "market_values",
    "milking_timers",
    "tracked_skills",
)

# Source tables glogger dropped that the store must not keep serving:
# absent source tables are skipped by the mirror loops, which would freeze
# the last copy forever — purge them so the store converges to the source.
_RETIRED_TABLES = ("stall_price_observations",)
# glogger's CDN mirrors + UI-only tables we must NOT ingest (ours is fresh).
SKIP_TABLES = {
    "items",
    "recipes",
    "abilities",
    "skills",
    "npcs",
    "quests",
    "sources",
    "tsys_client_info",
    "xp_tables",
    "recipe_ingredients",
    "cdn_version",
    "servers",
    "user_characters",
    # CDN/static mirrors glogger keeps but ours is fresher or not needed:
    "achievements",
    "areas",
    "foods",
    "poems",
    "npc_skills",
    "item_uses",
    # Glogger UI/planning state (not play history):
    "crafting_projects",
    "crafting_project_entries",
    "build_presets",
    "build_preset_abilities",
    "build_preset_cp_recipes",
    "build_preset_mods",
    "build_preset_slot_items",
    "build_remembered_gear",
    "price_helper_entries",
    "price_helper_quotes",
    "event_log",
    "sales_history",
    "brewing_discoveries",
    "user_timers",
    "open_multihit_nodes",
    "player_prev_ingests",
    "recipe_items_hidden",
    "market_prices",
    "imported_enemy_kill_loot_agg",
    "imported_enemy_kills_agg",
    "imported_kill_sources",
    # Parsed per-snapshot projections (lossy) — raw_json sheets are mirrored instead:
    "character_active_quests",
    "character_currencies",
    "character_npc_favor",
    "character_recipe_completions",
    "character_skill_levels",
    "character_stats",
    "snapshot_skill_abilities",
    "character_snapshot_items",
    # Chat/log ingest internals (ours come from session/glogger-derived tables):
    "chat_messages",
    "chat_item_links",
    "log_file_positions",
    "schema_migrations",
    "sqlite_sequence",
    "backfill_cursors",
    "backfill_file_identity",
    "chat_messages_fts",
    "chat_messages_fts_data",
    "chat_messages_fts_idx",
    "chat_messages_fts_docsize",
    "chat_messages_fts_config",
}


def unclassified_glogger_tables(src_tables: set[str]) -> list[str]:
    """Source tables we neither mirror nor intentionally skip. A non-empty
    result means glogger added tables our ingest doesn't know about yet."""
    known = (
        set(_EVENT_TABLES)
        | set(_LEDGER_TABLES)
        | set(_STATE_TABLES)
        | set(_FULL_TABLES)
        | set(_BASELINE_TABLES)
        | set(_LIVE_TABLES)
        | set(_RETIRED_TABLES)
        | set(SKIP_TABLES)
        | {"character_snapshots", "character_item_snapshots"}
    )
    return sorted(t for t in src_tables if t not in known)


# Manifest namespace: MANIFEST_PATH()["glogger"] = {"<table>": {...}}
# Event tables carry {"wm": <int id watermark>}.

# --- stall_events refinement ---------------------------------------------
# glogger's own stall parser leaves four game-log line kinds as action=
# 'unknown' with NULL item/price fields (observed corpus: 78 hire fees,
# 3 visitor notes, 1 hide, 1 shop-tag). The raw_message is the unambiguous
# game line, so we re-classify on ingest and fill what the line states:
#   hire_stall   "<Name> paid <N> Councils to hire <NPC> for [another]
#                24 hours[. Paid hours remaining = H]" → price_total=N
#   visitor_note "<Player> sent a note to shop owner"     → player=sender
#   hid_item     "<Name> hid <Item> from shoppers"        → item=Item
#   shop_tag     "<Name> set shop tag to \"<Tag>\""       → item=Tag
# 'unknown' stays for anything still unrecognized (parser-contract literal).
# Since glogger v87+ the parser writes hire rows as action='hired' itself
# (v87 backfills action/player/price_total, v88 stamps owner=player); the
# store contract stays 'hire_stall', so those rows are renamed on ingest
# (filling any field v87/v88 left empty from the same raw_message shape).
_STALL_HIRE_RE = re.compile(
    r"^(?P<who>.+?) paid (?P<fee>\d+) Councils to hire (?P<npc>.+?) for "
    r"(?:another )?24 hours"
)
_STALL_NOTE_RE = re.compile(r"^(?P<who>.+?) sent a note to shop owner$")
_STALL_HIDE_RE = re.compile(r"^(?P<who>.+?) hid (?P<item>.+?) from shoppers$")
_STALL_TAG_RE = re.compile(r"^(?P<who>.+?) set shop tag to (?P<tag>.+)$")


def _fill_hire_fields(row: list, idx: dict[str, int], raw: str) -> None:
    """Fill hire-fee fields from the raw game line wherever glogger left them
    empty (pre-v87 rows, or a future parser shape that stores less). Never
    overwrites a value glogger already set."""
    if m := _STALL_HIRE_RE.match(raw):
        if not row[idx["player"]]:
            row[idx["player"]] = m.group("who")
        if row[idx["price_total"]] is None:
            row[idx["price_total"]] = int(m.group("fee"))
        if not row[idx["owner"]]:
            row[idx["owner"]] = m.group("who")


def _refine_stall_row(row: tuple, cols: list[str]) -> tuple:
    """Re-classify one mirrored stall_events row. Only action='unknown' rows
    are re-classified; glogger-native action='hired' rows are renamed to the
    store's 'hire_stall' contract. A recognized kind sets action and whatever
    fields the line itself states (never invents values glogger left NULL)."""
    idx = {c: i for i, c in enumerate(cols)}
    row = list(row)
    if row[idx["action"]] == "hired":
        row[idx["action"]] = "hire_stall"
        _fill_hire_fields(row, idx, row[idx["raw_message"]] or "")
        return tuple(row)
    if row[idx["action"]] != "unknown":
        return tuple(row)
    raw = row[idx["raw_message"]] or ""
    if _STALL_HIRE_RE.match(raw):
        row[idx["action"]] = "hire_stall"
        _fill_hire_fields(row, idx, raw)
    elif m := _STALL_NOTE_RE.match(raw):
        row[idx["action"]] = "visitor_note"
        row[idx["player"]] = m.group("who")
    elif m := _STALL_HIDE_RE.match(raw):
        row[idx["action"]] = "hid_item"
        row[idx["item"]] = m.group("item")
    elif m := _STALL_TAG_RE.match(raw):
        row[idx["action"]] = "shop_tag"
        row[idx["item"]] = m.group("tag")
    return tuple(row)


def _copy_source_snapshot(src_db: Path, workdir: Path) -> Path:
    """Copy glogger.db (+ -wal/-shm) into workdir and return the copy path.

    Never opens the source DB — a plain file copy of db+wal captures a
    consistent-enough point-in-time snapshot; opening the COPY with sqlite
    replays the wal normally. If glogger is mid-write the copy may include a
    partial wal frame; sqlite handles torn wal frames on open.
    """
    copy_path = workdir / "glogger_snapshot.db"
    for suffix in ("", "-wal", "-shm"):
        f = Path(str(src_db) + suffix)
        if f.exists():
            shutil.copy2(f, Path(str(copy_path) + suffix))
    return copy_path


def _open_readonly(db: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    conn.execute("PRAGMA query_only=ON")
    return conn


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name = ?", (table,)
    ).fetchone()
    return bool(row)


def _columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]


def _witness_rows(sconn: sqlite3.Connection) -> list[tuple]:
    """Fullest-witness stall rows: glogger's insert-path dedupe, replayed read-only.

    glogger's storage key is (event_timestamp, raw_message, entry_index), but
    entry_index is per-book position (oldest = 0), so overlapping books hold
    the same line at different indexes. Its insert path dedupes per logical
    line (owner, event_timestamp, raw_message): per line, the fullest batch
    (batch = log_title/log_timestamp, most rows; ties go to the newest batch
    by MAX(id)) is the witness — only its rows survive. A partial-overlap
    batch carrying fewer copies inserts nothing (its occurrences are already
    witnessed). Same-batch repeats (one created_at, N contiguous indexes)
    are genuine multi-buys and stay.

    The store mirrors that: per logical line keep exactly the witness batch's
    rows. Keyed on (owner, event_timestamp, raw_message) with the batch tiebreak, so
    genuine same-minute repeats (Deradon's 8x bulk buys, the 6x Dwarven N Core
    / Orcish Steel drains, Saltpeter 30x) survive while cross-batch re-import
    replays collapse. Ledger-note lines (hire/visitor/hide/shop-tag, refined
    from unknown) participate like any other line.
    """
    cols = _columns(sconn, "stall_events")
    ci = {c: i for i, c in enumerate(cols)}
    order = ", ".join(f'"{c}"' for c in cols)
    rows = sconn.execute(f"SELECT {order} FROM stall_events ORDER BY id").fetchall()
    groups: dict[tuple, dict[tuple, list]] = {}
    for row in rows:
        key = (row[ci["owner"]] or "", row[ci["event_timestamp"]], row[ci["raw_message"]])
        batch = (row[ci["log_title"]], row[ci["log_timestamp"]])
        groups.setdefault(key, {}).setdefault(batch, []).append(row)
    keep: list[tuple] = []
    for batches in groups.values():
        # Fullest batch wins; ties go to the newest (max id).
        win = max(batches.values(), key=lambda rs: (len(rs), max(r[ci["id"]] for r in rs)))
        keep.extend(win)
    keep.sort(key=lambda r: r[ci["id"]] if r[ci["id"]] is not None else 0)
    return keep


def _ensure_table(conn: sqlite3.Connection, table: str, cols: list[str]) -> None:
    """Mirror the source table's columns; `id` (event tables) becomes the PK so
    INSERT OR REPLACE is idempotent across watermark-race replays."""
    col_defs = ", ".join(f'"{c}"' for c in cols)
    if "id" in cols:
        col_defs += ', PRIMARY KEY ("id")'
    conn.execute(f'CREATE TABLE IF NOT EXISTS "{table}" ({col_defs})')
    if table == "stall_events":
        # The pre-witness mirror kept a signature UNIQUE index (ux_stall_sig)
        # that collapsed genuine same-minute repeats (Deradon's 8x bulk buys).
        # The witness mirror converges by DELETE + re-INSERT every sync, so
        # drop the legacy index when present — keeping it would re-collapse
        # the witness rows on insert.
        conn.execute('DROP INDEX IF EXISTS "ux_stall_sig"')


def _ensure_mirrored(
    conn: sqlite3.Connection, table: str, cols: list[str], pk: tuple[str, ...] | None = None
) -> bool:
    """Ensure the store table matches the source columns, rebuilding on drift.

    glogger owns the schema and adds columns over time; a CREATE-IF-NOT-EXISTS
    mirror keeps the stale shape forever and the next INSERT fails with "no
    column named". Compare PRAGMA column lists and DROP + recreate on mismatch
    (callers re-copy the full table contents right after). Pass pk for tables
    whose PRIMARY KEY is not the default ("id" column): the PK is compared
    too, so a PK-only change (same columns, new key) also rebuilds instead
    of silently keeping the stale key shape. Returns True when the table was
    dropped/recreated (caller must re-copy full rows, not an incremental tail)."""
    rebuilt = False
    existed = _table_exists(conn, table)
    if existed:
        have = _columns(conn, table)
        if have != list(cols):
            conn.execute(f'DROP TABLE "{table}"')
            rebuilt = True
        elif pk is not None:
            info = conn.execute(f'PRAGMA table_info("{table}")').fetchall()
            have_pk = [r[1] for r in sorted(info, key=lambda r: r[5]) if r[5]]
            if have_pk != list(pk):
                conn.execute(f'DROP TABLE "{table}"')
                rebuilt = True
    else:
        rebuilt = True
    if pk is None:
        _ensure_table(conn, table, cols)
    else:
        col_defs = ", ".join(f'"{c}"' for c in cols)
        col_defs += f", PRIMARY KEY ({', '.join(f'"{c}"' for c in pk)})"
        conn.execute(f'CREATE TABLE IF NOT EXISTS "{table}" ({col_defs})')
    return rebuilt


def _manifest() -> dict:
    try:
        return (json.loads(MANIFEST_PATH.read_text(encoding="utf-8")) or {}).get("glogger", {})
    except OSError:
        return {}
    except ValueError:
        try:
            backup = MANIFEST_PATH.with_suffix(".json.corrupt")
            if not backup.exists():
                os.replace(MANIFEST_PATH, backup)
                print(f"WARNING: corrupt manifest backed up to {backup}; rebuilding manifest state")
            else:
                print(f"WARNING: corrupt manifest at {MANIFEST_PATH}; using empty manifest state")
        except OSError:
            print(f"WARNING: corrupt manifest at {MANIFEST_PATH}; using empty manifest state")
        return {}


def _save_manifest(per_table: dict) -> None:
    try:
        state = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    except OSError:
        state = {}
    except ValueError:
        try:
            backup = MANIFEST_PATH.with_suffix(".json.corrupt")
            if not backup.exists():
                os.replace(MANIFEST_PATH, backup)
                print(f"WARNING: corrupt manifest backed up to {backup}; rebuilding manifest state")
            else:
                print(f"WARNING: corrupt manifest at {MANIFEST_PATH}; using empty manifest state")
        except OSError:
            print(f"WARNING: corrupt manifest at {MANIFEST_PATH}; using empty manifest state")
        state = {}
    state["glogger"] = per_table
    MANIFEST_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = MANIFEST_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=1), encoding="utf-8")
    os.replace(tmp, MANIFEST_PATH)


def ingest_glogger(
    conn: sqlite3.Connection,
    glogger_db: Path | None = None,
) -> dict[str, int]:
    """Ingest glogger's behavioral tables into the store.

    Returns {"<table>": rows_present} for every ingested table, plus metadata
    keys: "glogger_snapshots" (the source's latest character_snapshots.id).
    stall_events reports the witness-set size (re-copied every sync, not a
    watermark delta); other event tables report {"<table>": rows_added} plus
    "<table>_wm" watermarks (metadata keys, not row counts; callers printing
    summaries should filter them).

    Missing source DB is a no-op (returns {}); the store build never fails
    for an absent glogger install. Witness/baseline/state re-copies propagate
    source deletions on the next sync; id-watermarked event tables do not.
    """
    src, explicit = resolve_glogger_db(glogger_db)
    if not src.exists() and not explicit and PERSONAL_GLOGGER_DB.exists():
        # Release build absent — fall back to the legacy Personal install
        # so the store never silently loses the glogger source.
        src = PERSONAL_GLOGGER_DB
    if not src.exists():
        print(f"glogger DB not found at {src}; skipping glogger tables.")
        return {}

    with tempfile.TemporaryDirectory(prefix="pgrag-glogger-") as tmp:
        copy_path = _copy_source_snapshot(src, Path(tmp))
        try:
            sconn = _open_readonly(copy_path)
        except sqlite3.Error as exc:
            print(f"glogger DB unreadable ({exc}); skipping glogger tables.")
            return {}
        try:
            counts = _ingest_from_snapshot(conn, sconn)
        finally:
            sconn.close()
    return counts


def _latest_sheets(sconn: sqlite3.Connection, table: str) -> list[tuple[str, str, str, dict, str]]:
    """Newest usable sheet per (character, server), newest first in glogger.

    Skips unparseable rows (client mid-write) so a corrupt newest falls back
    to the previous good one, and skips rows whose body Character disagrees
    with the row's character_name — the client writes Character='???'
    Race='Error' when the sheet is momentarily unreadable (AreaCasino /
    AreaEltibule logouts), and storing that body would mirror a phantom
    third character (the retired Reports scan filtered the same bodies).
    Returns (character, server, ts, data, raw) per surviving key.
    """
    key_count = sconn.execute(
        "SELECT count(*) FROM (SELECT DISTINCT character_name, server_name"
        f' FROM "{table}" WHERE raw_json IS NOT NULL AND raw_json <> ' + "''" + ")"
    ).fetchone()[0]
    if not key_count:
        return []
    rows = sconn.execute(
        "SELECT character_name, server_name, snapshot_timestamp, raw_json"
        f' FROM "{table}" WHERE raw_json IS NOT NULL AND raw_json <> ' + "''"
        " ORDER BY snapshot_timestamp DESC"
    )
    seen: set[tuple[str, str]] = set()
    out: list[tuple[str, str, str, dict, str]] = []
    for character, server, ts, raw in rows:
        if (character, server) in seen:
            continue
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(data, dict):
            continue
        body = data.get("Character")
        # Strip like the retired Reports scan: a padded body is still this
        # character's sheet. Empty raw_json cannot reach it (the query filters
        # NULL/empty raw_json), but a well-formed body can still be blank
        # ('{"Character":""}') — skip it, never mirror a phantom '' key.
        if not isinstance(body, str) or not body.strip() or body.strip() != character:
            # Corrupt-export body ('???', '' or a mismatched slot): the row's
            # key is real but the body is not this character's sheet — skip it
            # and keep looking for this key's previous good snapshot.
            continue
        seen.add((character, server))
        out.append((character, server, ts, data, raw))
        # Stop once every (character, server) key has its newest usable sheet:
        # the ~105 MB of older raw_json snapshots stay unread in SQLite.
        if len(seen) >= key_count:
            break
    return out


def _ingest_from_snapshot(conn: sqlite3.Connection, sconn: sqlite3.Connection) -> dict[str, int]:
    """One sync pass. stall_events re-copies the witness set every sync
    (DELETE + INSERT, converging to glogger's fullest-batch-per-line state);
    other event tables copy only NEW rows (id > watermark); snapshot/state
    tables re-copy when their freshness signal advances; baselines and the
    chat-driven ledgers (no id, no snapshot gate) re-copy unconditionally;
    retired source tables are dropped. A no-op rerun returns 0 new rows for
    watermarked tables — idempotent per build_store's rerun-counts contract."""
    counts: dict[str, int] = {}
    per_table = _manifest()
    src_tables = {r[0] for r in sconn.execute("SELECT name FROM sqlite_master WHERE type='table'")}

    def copy_rows(table: str, cols: list[str], rows, *, ensured: bool = False) -> int:
        if not ensured:
            _ensure_mirrored(conn, table, cols)
        if not rows:
            return 0
        placeholders = ", ".join("?" for _ in cols)
        col_list = ", ".join(f'"{c}"' for c in cols)
        conn.executemany(
            f'INSERT OR REPLACE INTO "{table}" ({col_list}) VALUES ({placeholders})',
            rows,
        )
        return len(rows)

    # --- snapshot watermark: latest character_snapshots.id -------------
    max_snapshot = 0
    if "character_snapshots" in src_tables:
        row = sconn.execute("SELECT MAX(id) FROM character_snapshots").fetchone()
        max_snapshot = int(row[0] or 0)

    # --- event tables: incremental by id > watermark -------------------
    for table in _EVENT_TABLES:
        if table not in src_tables:
            continue
        cols = _columns(sconn, table)
        refine = _refine_stall_row if table == "stall_events" else None
        if table == "stall_events":
            # Witness-converged mirror: glogger's insert path keeps exactly
            # the fullest batch per logical line, so the store re-copies the
            # witness set every sync (DELETE + INSERT) instead of an
            # ever-growing id tail. No watermark: batch membership (the
            # witness) can shift without any new max id.
            witness = _witness_rows(sconn)
            if refine:
                witness = [refine(row, cols) for row in witness]
            _ensure_mirrored(conn, table, cols)
            conn.execute(f'DELETE FROM "{table}"')
            added = copy_rows(table, cols, witness, ensured=True)
            counts[table] = added
            continue
        rebuilt = _ensure_mirrored(conn, table, cols)
        wm = 0 if rebuilt else int(per_table.get(table, {}).get("wm") or 0)
        rows = sconn.execute(
            f"SELECT {', '.join(chr(34) + c + chr(34) for c in cols)}"
            f' FROM "{table}" WHERE id > ? ORDER BY id',
            (wm,),
        ).fetchall()
        added = copy_rows(table, cols, rows, ensured=True)
        counts[table] = added
        if rows:
            per_table[table] = {"wm": int(rows[-1][cols.index("id")])}
            counts[f"{table}_wm"] = int(rows[-1][cols.index("id")])
        elif rebuilt:
            per_table.pop(table, None)
    # --- sheet mirrors: latest CharacterSheet + Storage raw_json --------
    # player_state readers were written against the game client's report JSON
    # (char_reports + player_items keyed by (character, server, ts)); glogger
    # captures the same exports verbatim, so mirror the sheets from raw_json instead
    # of scanning the Reports dir. Every sync converges the store to the
    # latest snapshot per (character, server) (DELETE + re-INSERT); no manifest
    # watermark — snapshot ids advance on every glogger poll, so a watermark
    # would re-copy every sync anyway.

    if "character_snapshots" in src_tables:
        _ensure_mirrored(
            conn,
            "char_reports",
            ["character", "server", "ts", "report"],
            pk=("character", "server", "ts"),
        )
        conn.execute('DELETE FROM "char_reports"')
        char_rows = 0
        for character, server, ts, data, raw in _latest_sheets(sconn, "character_snapshots"):
            conn.execute(
                "INSERT OR REPLACE INTO char_reports VALUES (?,?,?,?)",
                (character, server, data.get("Timestamp") or ts, raw),
            )
            char_rows += 1
        counts["char_reports"] = char_rows
    if "character_item_snapshots" in src_tables:
        _ensure_mirrored(
            conn,
            "player_items",
            [
                "character",
                "server",
                "ts",
                "type_id",
                "name",
                "rarity",
                "storage",
                "stack",
                "value",
                "imbue_power",
                "imbue_tier",
                "seq",
                "report",
            ],
            pk=("character", "server", "ts", "type_id", "name", "storage", "seq"),
        )
        conn.execute('DELETE FROM "player_items"')
        item_rows = 0
        # Storage dumps only: a CharacterSheet row carries no Items list, and
        # (like the retired Reports scan) only Report == "Storage" expands.
        for character, server, ts, data, _raw in _latest_sheets(sconn, "character_item_snapshots"):
            if data.get("Report") != "Storage":
                continue
            its = data.get("Timestamp") or ts
            for seq, item in enumerate(data.get("Items") or []):
                if not isinstance(item, dict):
                    continue
                conn.execute(
                    "INSERT OR REPLACE INTO player_items"
                    " (character, server, ts, type_id, name, rarity, storage, stack, value,"
                    " imbue_power, imbue_tier, seq, report) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        character,
                        server,
                        its,
                        item.get("TypeID"),
                        item.get("Name"),
                        item.get("Rarity"),
                        item.get("StorageVault"),
                        item.get("StackSize"),
                        item.get("Value"),
                        item.get("TSysImbuePower"),
                        item.get("TSysImbuePowerTier", item.get("TSysImbueTier")),
                        seq,
                        json.dumps(item, ensure_ascii=False),
                    ),
                )
                item_rows += 1
        counts["player_items"] = item_rows
    # --- live state tables: full re-copy keyed to the source snapshot --
    # (they upsert in place with no reliable per-row ordering; the manifest
    # snapshot id is the sole freshness signal.)
    prev_state_snap = int(per_table.get("__state_snapshot__", {}).get("snap") or -1)
    for table in _STATE_TABLES + _FULL_TABLES:
        if table not in src_tables:
            continue
        cols = _columns(sconn, table)
        if prev_state_snap == max_snapshot:
            rebuilt = _ensure_mirrored(conn, table, cols)
            if rebuilt:
                rows = sconn.execute(
                    f'SELECT {", ".join(chr(34) + c + chr(34) for c in cols)} FROM "{table}"'
                ).fetchall()
                added = copy_rows(table, cols, rows, ensured=True)
                counts[table] = added
            else:
                counts[table] = 0
            continue
        if _table_exists(conn, table):
            _ensure_mirrored(conn, table, cols)
            conn.execute(f'DELETE FROM "{table}"')
        rows = sconn.execute(
            f'SELECT {", ".join(chr(34) + c + chr(34) for c in cols)} FROM "{table}"'
        ).fetchall()
        added = copy_rows(table, cols, rows)
        counts[table] = added
    # --- baselines + chat-driven ledgers + mutable live tables: full re-copy
    # Baselines are user edits (recounts, manual counts) that advance with no
    # new character_snapshots row, so the snapshot watermark above cannot gate
    # them — re-copy every sync, same DELETE + re-INSERT as the state tables.
    # The _LEDGER_TABLES ride the same regime for the same reason (chat-log
    # scans advance them with no new snapshot) and because they carry no
    # integer id to watermark on. _LIVE_TABLES are small mutable/reference
    # tables (sessions, almanacs, timers, identity) that also mutate in place.
    for table in _BASELINE_TABLES + _LEDGER_TABLES + _LIVE_TABLES:
        if table not in src_tables:
            continue
        cols = _columns(sconn, table)
        if _table_exists(conn, table):
            _ensure_mirrored(conn, table, cols)
            conn.execute(f'DELETE FROM "{table}"')
        rows = sconn.execute(
            f'SELECT {", ".join(chr(34) + c + chr(34) for c in cols)} FROM "{table}"'
        ).fetchall()
        added = copy_rows(table, cols, rows)
        counts[table] = added
    # --- retired source tables: purge stale store copies -----------------
    # A dropped source table is skipped by every mirror loop above, which
    # would freeze its last copy forever — drop it so the store converges to
    # what glogger actually keeps (v86 dropped stall_price_observations with
    # the retired OCR capture surface).
    for table in _RETIRED_TABLES:
        if table in src_tables:
            continue
        if _table_exists(conn, table):
            conn.execute(f'DROP TABLE "{table}"')
        counts[table] = 0
    if max_snapshot > 0:
        per_table["__state_snapshot__"] = {"snap": max_snapshot}

    unknown = unclassified_glogger_tables(src_tables)
    if unknown:
        print(f"glogger: unclassified source tables (not mirrored): {unknown}")

    counts["glogger_snapshots"] = max_snapshot
    conn.commit()
    _save_manifest(per_table)
    return counts


def glogger_indexes(conn: sqlite3.Connection) -> None:
    """Hot-path indexes for the tool loop's typical glogger queries. Only
    indexes tables that exist (an absent glogger install yields none)."""
    stmts = (
        "CREATE INDEX IF NOT EXISTS idx_stall_action_item ON stall_events(action, item)",
        "CREATE INDEX IF NOT EXISTS idx_stall_event_ts ON stall_events(event_timestamp)",
        "CREATE INDEX IF NOT EXISTS idx_gift_npc ON game_state_gift_log(npc_key)",
        "CREATE INDEX IF NOT EXISTS idx_gift_time ON game_state_gift_log(gifted_at)",
        "CREATE INDEX IF NOT EXISTS idx_kills_enemy ON enemy_kills(enemy_name)",
        "CREATE INDEX IF NOT EXISTS idx_kills_zone ON enemy_kills(zone)",
        "CREATE INDEX IF NOT EXISTS idx_deaths_area ON character_deaths(area)",
        "CREATE INDEX IF NOT EXISTS idx_tx_item ON item_transactions(item_name)",
        "CREATE INDEX IF NOT EXISTS idx_tx_kill_join ON item_transactions(character_name, server_name, from_entity_id, timestamp)",
        "CREATE INDEX IF NOT EXISTS idx_favor_npc ON favor_events(npc_key)",
        "CREATE INDEX IF NOT EXISTS idx_favor_char_ts ON favor_events(character_name, server_name, timestamp)",
        "CREATE INDEX IF NOT EXISTS idx_xp_awards_skill ON chat_xp_awards(character_name, server_name, skill_id)",
        "CREATE INDEX IF NOT EXISTS idx_council_char_ts ON council_events(character_name, server_name, event_ts)",
        "CREATE INDEX IF NOT EXISTS idx_quest_accepts_char_ts ON quest_accepts(character_name, server_name, accepted_at)",
        "CREATE INDEX IF NOT EXISTS idx_gs_skills_char ON game_state_skills(character_name, server_name, skill_id)",
        (
            "CREATE INDEX IF NOT EXISTS idx_stall_baseline_owner_item ON"
            " stall_inventory_baseline(owner, item)"
        ),
    )
    for stmt in stmts:
        table = stmt.split(" ON ")[1].split("(")[0].strip()
        if not _table_exists(conn, table):
            continue
        conn.execute(stmt)
    conn.commit()
