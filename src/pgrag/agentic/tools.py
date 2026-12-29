"""Tool executor for the agentic SQL loop: the five tools the LLM can call.

Each tool returns LLM-facing markdown (or an error string — errors are data
for the model to self-correct, never exceptions that abort the loop). All
state comes from the SQLite store built by pgrag.agentic.store, including the
generated corpus (`documents` + `documents_fts`) that corpus_search ranks with
FTS5 `bm25()`.
"""

from __future__ import annotations

import dataclasses
import json
import re
import sqlite3
from pathlib import Path

DEFAULT_STORE = "data/sqlite_gorgon.db"

AVAILABLE_TOOLS = "sql_query, find_entities, get_page, corpus_search, corpus_get_doc, player_state"

# Tables whose facts are first-class SQL tables in the store: `--corpus tool`
# filters them out of corpus_search, keeping the lexical arm for prose/docs.
# (Ported from the deleted tool-corpus derive's drop list.)
_TOOL_FILTER_TABLES = frozenset(
    {
        "items",
        "effects",
        "sources_items",
        "sources_recipes",
        "sources_abilities",
        "tsysclientinfo",
        "itemuses",
        "advancementtables",
        "xptables",
        "attributes",
        "playertitles",
        "ai",
        "landmarks",
        "storagevaults",
        "enums",
        "schema",
        "mechanic",
    }
)

# Query-side stopwords for corpus_search (ported from the deleted BM25 index:
# the FTS index keeps every token). A long natural-language question otherwise
# ranks docs that merely repeat function words above the doc holding the
# answer. A query made ONLY of them keeps them rather than returning nothing.
# `off`/`only`/`under` are DELIBERATELY absent: hyphenated corpus vocabulary
# tokenizes to them (Off-Hand, Off-Guard, '(Fae Only)') and dropping them
# inverts those queries. Contract: tests/test_agentic_tools.py.
_QUERY_STOPWORDS = frozenset(
    (
        "a",
        "about",
        "above",
        "after",
        "again",
        "against",
        "all",
        "am",
        "an",
        "and",
        "any",
        "are",
        "as",
        "at",
        "be",
        "because",
        "been",
        "before",
        "being",
        "below",
        "between",
        "both",
        "but",
        "by",
        "can",
        "cannot",
        "could",
        "did",
        "do",
        "does",
        "doing",
        "down",
        "during",
        "each",
        "few",
        "for",
        "from",
        "further",
        "had",
        "has",
        "have",
        "having",
        "he",
        "her",
        "here",
        "hers",
        "herself",
        "him",
        "himself",
        "his",
        "how",
        "i",
        "if",
        "in",
        "into",
        "is",
        "it",
        "its",
        "itself",
        "just",
        "me",
        "more",
        "most",
        "must",
        "my",
        "myself",
        "no",
        "nor",
        "not",
        "of",
        "on",
        "once",
        "or",
        "other",
        "ought",
        "our",
        "ours",
        "ourselves",
        "out",
        "over",
        "own",
        "same",
        "she",
        "should",
        "so",
        "some",
        "such",
        "than",
        "that",
        "the",
        "their",
        "theirs",
        "them",
        "themselves",
        "then",
        "there",
        "these",
        "they",
        "this",
        "those",
        "through",
        "to",
        "too",
        "until",
        "up",
        "very",
        "was",
        "we",
        "were",
        "what",
        "when",
        "where",
        "which",
        "while",
        "who",
        "whom",
        "why",
        "with",
        "would",
        "you",
        "your",
        "yours",
        "yourself",
        "yourselves",
    )
)

_UNKNOWN = f"Unknown tool: {{name}}. Available: {AVAILABLE_TOOLS}"


# sql_query: read-only + bounded.
_READONLY_URI = "file:{path}?mode=ro"
_FORBIDDEN_RE = re.compile(
    r"^\s*(?:--.*?\n\s*|/\*.*?\*/\s*)*"
    r"(pragma|insert|update|delete|drop|alter|attach|detach|vacuum|begin|replace|create)\b",
    re.IGNORECASE,
)
# LIMIT already present (not inside a string literal)?  Conservative check:
# a bare word LIMIT anywhere in the statement.
_LIMIT_RE = re.compile(r"\blimit\b", re.IGNORECASE)
_DEFAULT_LIMIT = 200
_OPS_BUDGET = 2_000_000
_CELL_CAP = 200
_SQL_ERROR_PREFIX = "SQL error: "

# find_entities / get_page / corpus_search caps (plan).
_ENTITIES_MAX = 20
_PAGE_CAP = 20_000
# Per-hit text shown by corpus_search. 400 cut every hit before its tail, and a
# corpus doc has no other reader for long profiles (get_page serves wiki titles
# only; corpus_get_doc covers chunked parents), so anything past the cut was
# unreachable: skillprofile_Pooping_chunk_0 (871 chars) hides `Requires Beast`
# at 788 and the gourmand food-quality note at 451, skillprofile_Gardening_chunk_4
# (1089) hides the trainers at 703-830. 10 hits x 2000 + prefixes ≈ 20.6K
# exceeds the loop's 12000-char tool-result cap, so multi-hit rounds cap via
# _cap/_cap_rows (loop.py); the wider window buys single-hit tail visibility.
_SEARCH_SNIPPET = 2000
_ENTITY_SNIPPET = 120


class QueryBudgetExceeded(Exception):
    pass


def _conn(store_path: str) -> sqlite3.Connection:
    return sqlite3.connect(
        _READONLY_URI.format(path=Path(store_path).resolve().as_posix()), uri=True
    )


def _md_table(headers: list[str], rows: list[tuple]) -> str:
    def cell(v) -> str:
        if v is None:
            s = ""
        elif isinstance(v, float) and v == int(v):
            s = str(int(v))
        else:
            s = str(v)
        s = s.replace("|", "\\|").replace("\n", " ")
        return s[:_CELL_CAP]

    head = "| " + " | ".join(headers) + " |"
    sep = "| " + " | ".join("---" for _ in headers) + " |"
    body = ["| " + " | ".join(cell(v) for v in row) + " |" for row in rows]
    return "\n".join([head, sep, *body])


def _limit_wrapped(sql: str) -> str:
    if _LIMIT_RE.search(sql):
        return sql.rstrip().rstrip(";")
    return sql.rstrip().rstrip(";") + f" LIMIT {_DEFAULT_LIMIT}"


def _text_arg(args: dict, key: str, default: str = "") -> str:
    """Trimmed string value of ``args[key]``; ``default`` when absent or empty.

    Non-string values (``{"query": 123}``, a list, an object) are coerced with
    ``str``: tool arguments come from model-generated JSON, and a raw
    ``AttributeError`` from ``.strip()`` would escape ``execute_tool`` and
    break the "tool errors are strings" contract.
    """
    value = args.get(key)
    if value is None:
        return default
    text = value if isinstance(value, str) else str(value)
    return text.strip() or default


def _sql_query(store_path: str, args: dict) -> str:
    sql = _text_arg(args, "sql")
    if not sql:
        return "sql_query error: missing required argument 'sql'."
    if _FORBIDDEN_RE.match(sql):
        return "sql_query error: only single read-only SELECT statements are allowed."
    try:
        conn = _conn(store_path)
    except sqlite3.Error as exc:
        return f"{_SQL_ERROR_PREFIX}{exc}"
    ops = {"n": 0}

    def _progress():
        ops["n"] += 1
        return 1 if ops["n"] * 100_000 > _OPS_BUDGET else 0

    try:
        conn.set_progress_handler(_progress, 100_000)
        cur = conn.execute(_limit_wrapped(sql))
        rows = cur.fetchmany(_DEFAULT_LIMIT + 1)
    except sqlite3.OperationalError as exc:
        conn.close()
        if "interrupted" in str(exc).lower():
            return (
                f"sql_query error: query exceeded the {_OPS_BUDGET:,}-operation "
                "budget. Rewrite it narrower: filter on indexed columns "
                "(items.code, items.name, recipes.skill, recipes.skill_level_req, "
                "recipes.internal_name, chat_events.channel/speaker/ts, "
                "player_items.name) or FTS-match tables (entity_names) "
                "instead of full scans. chat_events text has NO index — don't "
                "LIKE-filter its text column; filter channel/speaker/ts and "
                "query stall_events for sale prices."
            )
        return f"{_SQL_ERROR_PREFIX}{exc}"
    except sqlite3.Error as exc:
        conn.close()
        return f"{_SQL_ERROR_PREFIX}{exc}"
    conn.close()

    headers = [d[0] if d[0] else f"col{i}" for i, d in enumerate(cur.description)]
    if not rows:
        return "0 rows.\n(no results)"
    if len(rows) > _DEFAULT_LIMIT:
        rows = rows[:_DEFAULT_LIMIT]
        note = f"\n…[truncated at {_DEFAULT_LIMIT} rows]"
    else:
        note = ""
    return f"{len(rows)} rows.\n" + _md_table(headers, rows) + note


def _find_entities(store_path: str, args: dict) -> str:
    query = _text_arg(args, "query")
    if not query:
        return "find_entities error: missing required argument 'query'."
    # Fold apostrophe variants before FTS5 MATCH (same reason as _fts_query:
    # U+02BC is a Unicode letter, so an unfolded variant is one term that
    # never matches the indexed ASCII-apostrophe name), then split on the
    # folded apostrophe: FTS5 rejects a bare `'` as a query syntax error
    # (which would force the exact-phrase fallback and drop OR operators),
    # while unicode61 indexes the apostrophe as a token separator anyway.
    query = query.translate(_APOSTROPHE_MAP).replace("'", " ")
    etype = _text_arg(args, "type") or None
    try:
        conn = _conn(store_path)
    except sqlite3.Error as exc:
        return f"find_entities error: {exc}"

    def _query(match: str) -> list:
        sql = "SELECT name, type, snippet_source FROM entity_names WHERE entity_names MATCH ?"
        params: list = [match]
        if etype:
            sql += " AND type = ?"
            params.append(etype)
        sql += " ORDER BY rank LIMIT ?"
        params.append(_ENTITIES_MAX)
        return conn.execute(sql, params).fetchall()

    try:
        rows = _query(query)
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower():
            conn.close()
            return "find_entities error: entity index not built (re-run build_sqlstore.py)."
        # FTS5 syntax error from user query — fall back to quoted literal on
        # the SAME connection (closing it first made the retry raise
        # ProgrammingError: Cannot operate on a closed database) and keep the
        # type filter.
        try:
            rows = _query('"' + query.replace('"', '""') + '"')
        except sqlite3.Error as exc2:
            conn.close()
            return f"find_entities error: {exc2}"
    except sqlite3.Error as exc:
        conn.close()
        return f"find_entities error: {exc}"
    conn.close()
    if not rows:
        return "0 results."
    return f"{len(rows)} results:\n" + "\n".join(
        f"- {t} — {n} — {(s or '')[:_ENTITY_SNIPPET]}" for n, t, s in rows
    )


def _strip_wiki_markup(text: str, title: str = "") -> str:
    """Wiki dump to readable text: strip HTML tags, emphasis runs, and the
    loud MediaWiki template/heading noise. Infobox-style templates keep their
    ``key = value`` params (location/level facts live there); single-value
    templates (``{{Quote|...}}``, ``{{Item|...}}``) keep their payload.
    ``title`` resolves the {{msg:BASEPAGENAME}} magic word to the page's own
    name (headings like "Training {{msg:BASEPAGENAME}}" otherwise render the
    literal string)."""
    if title:
        text = re.sub(r"\{\{msg:BASEPAGENAME\}\}", title, text)
    text = re.sub(r"<[^>\n]+>", "", text)
    text = re.sub(r"'{2,5}", "", text)
    text = re.sub(r"\{\{msg:([^{}|]*)\}\}", r"\1", text)
    # Templates, innermost first. An infobox-style template (2+ `key = value`
    # params) keeps its params: the old "keep the last payload field" rule kept
    # only `lootlevel = 80` and dropped `locations = Povus rocky hillsides`
    # from the MOB infobox, losing every location fact on a page fetch. Single
    # value templates ({{Quote|source=X|text}}, {{Item|Y}}) keep the last field.
    while "{{" in text:
        start = text.find("{{")
        depth = 0
        i = start
        while i < len(text) - 1:
            if text[i : i + 2] == "{{":
                depth += 1
                i += 2
            elif text[i : i + 2] == "}}":
                depth -= 1
                i += 2
                if depth == 0:
                    break
            else:
                i += 1
        else:
            text = text[:start]
            break
        inner = text[start + 2 : i - 2]
        rest = inner.split("|")[1:]
        if len([p for p in rest if "=" in p]) >= 2:
            # Infobox: keep `key: value` so the param NAME stays readable. The
            # old value-only rendering left a bare "80" on the page, and the
            # model could not tell it was the loot level (ratkin-root-tender
            # "level 80" miss) — while dropping the param outright lost
            # `locations = Povus rocky hillsides` (the "rocky hillsides" miss).
            lines = []
            for param in rest:
                key, sep, value = param.partition("=")
                lines.append(f"{key.strip()}: {value.strip()}" if sep else param.strip())
            payload = "\n".join(lines)
        else:
            payload = rest[-1].strip() if rest else ""
        text = text[:start] + payload + text[i:]
    text = re.sub(r"^==+ ?(.*?) ?==+$", r"\n## \1", text, flags=re.M)
    text = re.sub(r"^__\w+__$", "", text, flags=re.M)
    text = re.sub(r"\{\||\|\}", "", text)
    # wiki links: [[File:...]] drops; [[a|b]] keeps the display part.
    text = re.sub(r"\[\[File:[^\]\n]*\]\]", "", text)
    text = re.sub(r"\[\[([^\]\n|]*)\|([^\]\n]*)\]\]", r"\2", text)
    text = re.sub(r"\[\[([^\]\n]*)\]\]", r"\1", text)
    # infobox/table param rows "|name = value" keep the value only.
    text = re.sub(r"^\s*\|[^|=\n]*=\s*", "", text, flags=re.M)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text


def _get_page(store_path: str, args: dict) -> str:
    title = _text_arg(args, "title")
    if not title:
        return "get_page error: missing required argument 'title'."
    try:
        conn = _conn(store_path)
    except sqlite3.Error as exc:
        return f"get_page error: {exc}"
    # Out of scope for the corpus_search guard: the executes below are
    # unguarded (a corrupt wiki_pages table would raise, not return a string).

    row = conn.execute(
        "SELECT title, text FROM wiki_pages WHERE title = ? COLLATE NOCASE", (title,)
    ).fetchone()
    if not row:
        cands = conn.execute(
            "SELECT title FROM wiki_pages WHERE title LIKE ? LIMIT 6",
            (f"%{title}%",),
        ).fetchall()
        conn.close()
        if not cands:
            return f"No wiki page matching '{title}'."
        names = ", ".join(c[0] for c in cands[:5])
        more = f" (+{len(cands) - 5} more)" if len(cands) > 5 else ""
        return (
            f"Ambiguous: '{title}' matches {len(cands)} pages. "
            f"Call get_page again with one of: {names}{more}"
        )
    conn.close()
    text = _strip_wiki_markup(row[1] or "", title=row[0])
    total = len(text)
    if total > _PAGE_CAP:
        text = text[:_PAGE_CAP] + f"…[truncated {total - _PAGE_CAP} chars]"
    return f"# {row[0]}\n{text}"


# Apostrophe-like characters a model or wiki may emit in an entity name:
# curly single quotes (U+2018-U+201B), modifier letter apostrophe (U+02BC),
# acute accent (U+00B4), prime (U+2032) and fullwidth apostrophe (U+FF07).
# Folded before FTS tokenization too: Python's \w treats U+02BC as a letter
# (one unsplit term) while SQLite's unicode61 splits ASCII apostrophes.
_APOSTROPHE_MAP = str.maketrans(
    {
        "\u2018": "'",
        "\u2019": "'",
        "\u201a": "'",
        "\u201b": "'",
        "\u02bc": "'",
        "\u00b4": "'",
        "\u2032": "'",
        "\uff07": "'",
    }
)


def _fts_query(query: str) -> str:
    """FTS5 MATCH expression for a natural-language query.

    Terms are OR-ranked (like the BM25 scorer this replaces: every doc holding
    any term scores, most terms wins) with prefix matching (`term*`) so
    inflections rank. Query-side stopwords are dropped (the index keeps every
    token); a query made only of them keeps them rather than matching nothing.
    Double quotes are stripped (an unbalanced quote is an FTS syntax error,
    i.e. zero results for a well-formed ask). Apostrophe variants fold to
    ASCII before tokenization so they split into the index's tokens.
    """
    folded = query.translate(_APOSTROPHE_MAP).lower()
    terms = [t for t in re.findall(r"\w+", folded) if t not in _QUERY_STOPWORDS]
    if not terms:
        terms = re.findall(r"\w+", folded)
    terms = list(dict.fromkeys(terms))  # repeated words add no FTS signal
    return " OR ".join(f'"{t}"*' for t in terms)


# Exact-name recipe routing for corpus_search: entity-name FTS candidates
# (then an exact whole-phrase query check) and the doc caps on routed recipes.
# An item made by more than _MAX_PRODUCER_RECIPES recipes is a generic
# byproduct (Empty Bottle: 400; Basic Fish Scales: 55) — skip its producer
# mapping so such a mention does not flood the hits with unrelated recipes.
_ENTITY_CANDIDATE_LIMIT = 200
_ROUTED_RECIPE_LIMIT = 10
_MAX_PRODUCER_RECIPES = 4


def _norm_text(text: str) -> str:
    """Lowercased, whitespace-collapsed, apostrophe-folded match key."""
    if not isinstance(text, str):
        text = str(text or "")
    return " ".join(text.translate(_APOSTROPHE_MAP).lower().split())


def _name_match_offset(name: str, qnorm: str) -> int:
    """Offset of ``name`` as a whole phrase in ``qnorm``, or -1.

    Names shorter than 4 characters never match. Hyphen counts as a word
    character, so the item 'Sugar' does not match inside 'Sugar-Laced'; a
    match must not touch an alphanumeric on either side. Returns the first
    *valid* occurrence (earlier rejected hits are skipped) so mention order
    follows the question's first real mention.
    """
    if len(name) < 4:
        return -1
    start = 0
    while True:
        i = qnorm.find(name, start)
        if i < 0:
            return -1
        before = qnorm[i - 1] if i > 0 else " "
        after = qnorm[i + len(name)] if i + len(name) < len(qnorm) else " "
        if not (before.isalnum() or before == "-") and not (after.isalnum() or after == "-"):
            return i
        start = i + 1


def _routed_recipe_ids(conn: sqlite3.Connection, query: str, fts_match: str) -> list[int]:
    """Recipe ids for item/recipe names stated verbatim in ``query``.

    Multi-item questions (e.g. five recipe scrolls at once) otherwise return
    only family-level wiki rows from FTS: bm25 prefers the short table-row
    docs, and the per-recipe docs — which carry the ingredient NAMES plus the
    v26 pre-joined 'Item codes (…)' line — never enter the model's context,
    so answers quote raw item codes or drop ingredients entirely. Routing is
    exact-name only: an entity_names FTS candidate must appear verbatim in
    the question (whitespace/case-normalized, apostrophe variants folded,
    word-bounded; when the candidate list saturates, every item/recipe display
    name and item internal alias is scanned instead). A matched item maps through its ``bestow_recipes``
    (recipe scroll → recipes it teaches) and its ``sources`` Recipe entries
    (crafted product → recipes producing it, skipped for generic byproducts
    made by > _MAX_PRODUCER_RECIPES recipes); a recipe name (or an item name
    shared with a recipe) maps to that recipe. Duplicate display-name items
    all route; internal-name aliases never override a display name. Order
    follows the question's first valid mention; duplicates dropped; capped at
    _ROUTED_RECIPE_LIMIT.
    """
    qnorm = _norm_text(query)
    if not qnorm:
        return []
    try:
        recipes = conn.execute("SELECT id, name, internal_name FROM recipes").fetchall()
        items = conn.execute(
            "SELECT code, name, internal_name, bestow_recipes FROM items"
        ).fetchall()
        candidates = conn.execute(
            "SELECT name, type FROM entity_names WHERE entity_names MATCH ? ORDER BY rank LIMIT ?",
            (fts_match, _ENTITY_CANDIDATE_LIMIT),
        ).fetchall()
    except sqlite3.Error:
        return []
    claimed: set[str] = set()
    mentions: list[tuple[int, str, str]] = []  # (first valid offset, type, name)
    if len(candidates) >= _ENTITY_CANDIDATE_LIMIT:
        # Saturated candidate list: common query words fill it (the live store
        # hits the limit on ordinary questions), so scan every item/recipe
        # display name plus item internal-name aliases instead of trusting
        # the ranking. Display names come first so an alias never shadows a
        # display name in `claimed`.
        pool = [("item", name) for _c, name, _i, _b in items if name]
        pool += [("item", internal) for _c, _n, internal, _b in items if internal]
        pool += [("recipe", rname) for _r, rname, _i in recipes if rname]
    else:
        pool = [
            (etype, str(name)) for name, etype in candidates if etype in ("item", "recipe") and name
        ]
    for etype, name in pool:
        norm = _norm_text(name)
        key = f"{etype}:{norm}"
        if not norm or key in claimed:
            continue
        pos = _name_match_offset(norm, qnorm)
        if pos < 0:
            continue
        claimed.add(key)
        mentions.append((pos, etype, name))
    if not mentions:
        return []
    mentions.sort(key=lambda m: (m[0], -len(m[2])))
    by_name: dict[str, list[int]] = {}
    by_internal: dict[str, list[int]] = {}
    for rid, rname, internal in recipes:
        norm = _norm_text(rname)
        if norm:
            by_name.setdefault(norm, []).append(rid)
        if internal:
            by_internal.setdefault(_norm_text(str(internal)), []).append(rid)
    items_by_norm: dict[str, list[tuple]] = {}
    for code, name, _internal, bestow in items:
        items_by_norm.setdefault(_norm_text(name), []).append((code, name, bestow))
    # Internal-name aliases only fill gaps: an earlier item's internal name
    # must not shadow a later item's display name (Hellfreeze Ointment's
    # internal 'Hellfreeze' vs the item named 'Hellfreeze').
    for code, name, internal, bestow in items:
        if internal:
            alias = _norm_text(str(internal))
            if alias and alias not in items_by_norm:
                items_by_norm[alias] = [(code, name, bestow)]
    matched_items: list[tuple] = []
    for _pos, etype, name in mentions:
        if etype == "item":
            matched_items.extend(items_by_norm.get(_norm_text(name), []))
    # One batched sources read for the matched items (Recipe entries are the
    # recipes that produce the item).
    producers: dict[int, list[int]] = {}
    if matched_items:
        keys = [f"item_{code}" for code, _n, _b in matched_items]
        placeholders = ",".join("?" * len(keys))
        try:
            for key, entries in conn.execute(
                f"SELECT item_key, entries FROM sources WHERE item_key IN ({placeholders})", keys
            ):
                code = int(key.removeprefix("item_"))
                try:
                    entry = json.loads(entries or "{}")
                except (TypeError, ValueError):
                    continue
                if not isinstance(entry, dict) or entry.get("type") != "Recipe":
                    continue
                try:
                    recipe_id = int(entry.get("recipeId"))
                except (TypeError, ValueError, OverflowError):
                    continue
                producers.setdefault(code, []).append(recipe_id)
        except sqlite3.Error:
            producers = {}
    ids: list[int] = []

    def add(rid) -> None:
        if rid is None:
            return
        rid = int(rid)
        if rid not in ids and len(ids) < _ROUTED_RECIPE_LIMIT:
            ids.append(rid)

    def add_item(code, item_name, bestow) -> None:
        if isinstance(bestow, str):
            for internal in bestow.split("|"):
                if internal.strip():
                    for rid in by_internal.get(_norm_text(internal), []):
                        add(rid)
        made_by = producers.get(code, [])
        if len(made_by) <= _MAX_PRODUCER_RECIPES:
            for rid in made_by:
                add(rid)
        for rid in by_name.get(_norm_text(item_name), []):
            add(rid)

    for _pos, etype, name in mentions:
        if etype == "recipe":
            for rid in by_name.get(_norm_text(name), []):
                add(rid)
            continue
        for code, item_name, bestow in items_by_norm.get(_norm_text(name), []):
            add_item(code, item_name, bestow)
    return ids


def _corpus_search(store_path: str, args: dict, corpus: str = "full") -> str:
    query = _text_arg(args, "query")
    if not query:
        return "corpus_search error: missing required argument 'query'."
    try:
        k = int(args.get("k") or 10)
    except (TypeError, ValueError, OverflowError):
        # OverflowError: JSON 1e400/Infinity decodes to float('inf'); a
        # non-finite or non-numeric k falls back to the default, never raises.
        k = 10
    k = max(1, min(k, 20))
    match = _fts_query(query)
    if not match:
        return "0 results."
    filt = (
        "AND tbl NOT IN ({})".format(",".join(f"'{t}'" for t in sorted(_TOOL_FILTER_TABLES)))
        if corpus == "tool"
        else ""
    )
    conn = None
    try:
        conn = _conn(store_path)
    except (sqlite3.Error, OSError) as exc:
        return f"corpus_search error: {exc}"
    try:
        rows = conn.execute(
            "SELECT d.id, d.name, d.tbl, substr(d.text, 1, ?) "
            "FROM documents_fts f JOIN documents d ON d.rowid = f.rowid "
            f"WHERE documents_fts MATCH ? {filt} ORDER BY bm25(documents_fts) LIMIT ?",
            (_SEARCH_SNIPPET, match, k),
        ).fetchall()
    except sqlite3.Error as exc:
        conn.close()
        return f"corpus_search error: {exc}"
    routed: list[tuple] = []
    routed_ids = _routed_recipe_ids(conn, query, match)
    if routed_ids:
        doc_ids = [f"recipe_{rid}" for rid in routed_ids]
        placeholders = ",".join("?" * len(doc_ids))
        try:
            by_id = {
                r[0]: r
                for r in conn.execute(
                    "SELECT id, name, tbl, substr(text, 1, ?) FROM documents"
                    f" WHERE id IN ({placeholders})",
                    (_SEARCH_SNIPPET, *doc_ids),
                )
            }
            routed = [by_id[did] for did in doc_ids if did in by_id]
        except sqlite3.Error:
            routed = []  # best-effort: keep the already-fetched FTS hits
    conn.close()
    # Routed exact-name recipe docs lead the hit list; the bm25 hits follow
    # (deduped by doc id) so a named entity's recipe docs never displace the
    # lexical ranking of unrelated docs.
    seen = {r[0] for r in routed}
    merged = routed + [r for r in rows if r[0] not in seen]
    if not merged:
        return "0 results."
    lines = [f"- {did} | {name or did} ({tbl}) | {snippet}" for did, name, tbl, snippet in merged]
    return f"{len(lines)} results:\n" + "\n".join(lines)


def _corpus_get_doc(store_path: str, args: dict) -> str:
    """Reassemble a chunked parent: chunk id (or parent id) -> parent + chunks.

    A corpus_search hit cut at _SEARCH_SNIPPET (2000) can end mid-section; when
    the question needs more of that profile, fetch the whole parent instead of
    spending extra corpus_search rounds. Errors are strings (execute_tool never
    raises). Output goes through the loop's _cap path via the caller.
    """
    doc_id = _text_arg(args, "id")
    if not doc_id:
        return "corpus_get_doc error: missing required argument 'id'."
    try:
        conn = _conn(store_path)
    except (sqlite3.Error, OSError) as exc:
        return f"corpus_get_doc error: {exc}"
    try:
        key = conn.execute(
            "SELECT COALESCE((SELECT parent_id FROM documents WHERE id = ?), ?) AS p",
            (doc_id, doc_id),
        ).fetchone()
        parent = (key[0] if key else None) or doc_id
        rows = conn.execute(
            "SELECT id, text, parent_id FROM documents WHERE id = ? OR parent_id = ?",
            (parent, parent),
        ).fetchall()
    except sqlite3.Error as exc:
        conn.close()
        return f"corpus_get_doc error: {exc}"
    conn.close()
    if not rows:
        return f"No document matching '{doc_id}'."

    def _chunk_key(rid: str) -> tuple:
        base, _, suffix = rid.rpartition("_chunk_")
        return (0, rid) if not suffix.isdigit() else (1, base, int(suffix))

    rows.sort(key=lambda r: (r[2] is not None, _chunk_key(r[0])))
    parts = [f"## {rid}\n{text or ''}" for rid, text, _pid in rows]
    return f"{len(rows)} part(s):\n" + "\n---\n".join(parts)


_CHAT_PRICE_CHANNELS = (
    "Trade",
    "Global",
    "Nearby",
    "Help",
    "Tell",
    "Guild",
    "Party",
)
# A price token in chat: a number carrying a unit ("500 each", "95c", "2k",
# "1500 gold", "290 ppu"), an @-ask ("@500"), a shop-list "for 18690", or a
# bare 5+-digit number ("phoenix egg 22690" — at that magnitude social chat is
# quoting prices). Chatter that merely names the item ("Anyone need
# fulgurite?", "took 2 minutes, 90 fulgurite", "wait for 30 minutes") is
# dropped.
_CHAT_PRICE_RE = re.compile(
    r"@\s*\d[\d,]*"
    r"|\b\d[\d,]*(?:\.\d+)?\s*(?:c|k|g|ea|ppu|each|per|council|councils|gold)\b"
    r"|\bfor\s+\d[\d,]{2,}"
    r"|\b\d[\d,]{4,}\b",
    re.IGNORECASE,
)


_CHAT_PRICE_HEADER = (
    "CHAT PRICE MENTIONS (other players' Trade/Global/etc. chatter — asking"
    " or wanting prices, NOT realized sales and not your own listings):"
)

_WORK_ORDER_HEADER = (
    "WORK ORDER (fixed turn-in payout — a guaranteed floor, not a market price and not your stall):"
)


def _chat_price_lines(conn: sqlite3.Connection, query: str, limit: int = 20) -> list[str]:
    """Best-effort price mentions for ``query`` in the player's chat logs.

    ``stall_events`` is the player's OWN ledger; chat is the only place a
    *market* ask from another player can appear ("WTB abrasive sand 500 each
    pst", "Selling ... Phase Duractor 2k each"). Yield is low and every hit is
    an asking/wanting price, never a realized sale, so each match is returned
    as its raw dated line and the caller labels it as a mention. Rows in noisy
    channels (Combat/Status/NPC Chatter/item-links/Error) and rows with no
    price-shaped token are skipped."""
    if not query:
        return []
    try:
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='chat_events'"
        ).fetchone()
        if not exists:
            return []
        placeholders = ",".join("?" * len(_CHAT_PRICE_CHANNELS))
        rows = conn.execute(
            "SELECT ts, channel, speaker, text FROM chat_events"
            f" WHERE channel IN ({placeholders}) AND text LIKE ?"
            " ORDER BY COALESCE(ts, '') DESC LIMIT 200",
            (*_CHAT_PRICE_CHANNELS, f"%{query}%"),
        ).fetchall()
    except sqlite3.Error:
        return []
    out: list[str] = []
    for ts, channel, speaker, text in rows:
        if not _CHAT_PRICE_RE.search(text or ""):
            continue
        snippet = " ".join((text or "").split())[:160]
        out.append(f"  {ts or '?'} | {channel} | {speaker or '?'}: {snippet}")
        if len(out) >= limit:
            break
    return out


def _item_name_like(query: str) -> list[str]:
    """LIKE patterns for a queried item name, singular-aware.

    CDN item names are singular ('Phoenix Egg'), but players (and the model,
    echoing a question) type plurals — 'Phoenix Eggs' does not contain
    'Phoenix Egg', so a plural query used to dead-end at 'no sales' with the
    player's own realized sale sitting in the ledger. Returns the pattern as
    typed plus the trailing-'s' trimmed one."""
    pats = [f"%{query}%"]
    if len(query) > 2 and query[-1] in "sS":
        pats.append(f"%{query[:-1]}%")
    return pats


def _work_order_lines(conn: sqlite3.Connection, query: str) -> list[str]:
    """Guaranteed per-unit payout when the queried item is a work-order turn-in.

    A work order is a repeatable Collect quest (its scroll is 'Work Order for
    X', Industry-gated) whose reward is WorkOrderCurrency: the councils are
    fixed, so payout ÷ required count is the item's guaranteed floor — the
    number a vendor value (items.value) or a stall price never shows. Only
    items that ARE a Collect objective get a line; most items have no work
    order at all, and that must not read as a dead end."""
    try:
        pats = _item_name_like(query)
        clause = " OR ".join("name LIKE ?" for _ in pats)
        item = conn.execute(
            f"SELECT internal_name, name FROM items WHERE {clause}"
            " ORDER BY LENGTH(name), name LIMIT 1",
            pats,
        ).fetchone()
        if item is None or not item[0]:
            return []
        internal, item_name = item
        rows = conn.execute(
            "SELECT q.id, q.name, json_extract(o.value, '$.Number'), q.rewards"
            " FROM quests q, json_each(q.objectives) o"
            " WHERE json_extract(o.value, '$.Type') = 'Collect'"
            " AND json_extract(o.value, '$.ItemName') = ?"
            " AND q.rewards LIKE '%WorkOrderCurrency%'",
            (internal,),
        ).fetchall()
        scroll = conn.execute(
            "SELECT name, skill_reqs FROM items WHERE keywords LIKE '%WorkOrder%'"
            f" AND ({clause}) ORDER BY LENGTH(name), name LIMIT 1",
            pats,
        ).fetchone()
    except sqlite3.Error:
        return []
    out: list[str] = []
    for qid, quest_name, count, rewards in rows:
        try:
            rw = json.loads(rewards or "[]")
        except ValueError:
            rw = []
        amount = next((w.get("Amount") for w in rw if w.get("T") == "WorkOrderCurrency"), None)
        if not amount:
            continue
        n = count or 1
        xp = next((w for w in rw if w.get("T") == "SkillXp" and w.get("Xp")), None)
        xp_txt = f" + {xp['Xp']:g} {xp.get('Skill', '')} XP".rstrip() if xp else ""
        lines = [
            (
                f"work order: {n:g} x {item_name} -> {amount:,.0f} councils"
                f" (~{amount / n:,.0f} each){xp_txt} [quest '{quest_name}', id {qid}]"
            )
        ]
        if scroll:
            gate = f", requires {scroll[1]}" if scroll[1] else ""
            lines.append(f"  scroll: {scroll[0]}{gate}")
        out.extend(lines)
    return out


def _stall_item_base_value(conn: sqlite3.Connection, query: str) -> str | None:
    """CDN base value (items.value) for a queried item name.

    The fallback when the stall ledger holds no price for the item: dead-ending
    at "no price" is useless for the zero-stall-history items (Gloamwood,
    Soulbiter Larva, Orcish N Core, most slabs/sands) — surface the base value
    instead, clearly labeled as the vendor floor and NOT a realized sale.

    Recipe-scroll ambiguity: "Great Forest Masquerade Mask" used alone names
    the crafted PRODUCT (value 180), but a pricing question about "Tailoring
    recipes" means the SCROLL ('Tailoring: Great Forest Masquerade Mask',
    value 1525). When the query has no skill prefix, also try the known
    recipe-scroll prefixes ('Tailoring:', 'Cooking:', 'Blacksmithing:', ...)
    and prefer the scroll row when one matches — the scroll is the tradeable
    recipe item, the product is crafted gear."""
    try:
        row = conn.execute(
            "SELECT name, value FROM items WHERE name = ? COLLATE NOCASE", (query,)
        ).fetchone()
        if row is None:
            pats = _item_name_like(query)
            clause = " OR ".join("name LIKE ?" for _ in pats)
            row = conn.execute(
                f"SELECT name, value FROM items WHERE {clause} ORDER BY LENGTH(name), name LIMIT 1",
                pats,
            ).fetchone()
        if row is not None and not row[0].startswith(
            tuple(p + " " for p in _RECIPE_SCROLL_PREFIXES)
        ):
            # Bare product name matched (or its LIKE variant): prefer the
            # recipe scroll when one exists — the scroll is the tradeable
            # recipe item, the product is crafted gear.
            scroll = _recipe_scroll_match(conn, query)
            if scroll is not None:
                row = scroll
    except sqlite3.Error:
        return None
    if row is None or row[1] is None:
        return None
    return f"base value (items.value, the vendor floor — NOT a stall price): {row[0]} {row[1]:g}"


_RECIPE_SCROLL_PREFIXES = (
    "Tailoring:",
    "Cooking:",
    "Blacksmithing:",
    "Carpentry:",
    "Alchemy:",
    "Brewing:",
    "Cheesemaking:",
    "Fletching:",
    "Jewelry Crafting:",
    "Leatherworking:",
    "Masonry:",
    "Shoe Making:",
    "Sigil Scripting:",
    "Textile Creation:",
    "Toolcrafting:",
    "Weaponsmithing:",
)


def _recipe_scroll_family(conn: sqlite3.Connection, query: str, limit: int = 40) -> list[str]:
    """Every recipe-scroll row matching ``query`` (name + base value each).

    A family query ('Masquerade Mask', 'Bat Witch Hat') spans many scroll
    tiers; resolving it to ONE row (the shortest LIKE hit) hides the other
    tiers' values — the live miss priced Nice-tier scrolls and left both
    Great-tier scrolls 'not stated'. List each matching scroll individually
    so a per-item price answer can quote them all. Capped at 40 rows (~2.6K
    chars, well under the tool-result cap): a broad query ('Tailoring', 285
    scrolls) still notes the remainder instead of dumping everything."""
    try:
        pats = _item_name_like(query)
        like_clause = " OR ".join("name LIKE ?" for _ in pats)
        prefix_clause = " OR ".join("name LIKE ? ESCAPE '\\'" for _ in _RECIPE_SCROLL_PREFIXES)
        scroll_pats = [f"{p} %{q}%" for p in _RECIPE_SCROLL_PREFIXES for q in pats]
        total = conn.execute(
            f"SELECT COUNT(*) FROM items WHERE ({like_clause}) AND ({prefix_clause})",
            (*pats, *scroll_pats),
        ).fetchone()[0]
        rows = conn.execute(
            f"SELECT name, value FROM items WHERE ({like_clause})"
            f" AND ({prefix_clause}) ORDER BY name LIMIT ?",
            (*pats, *scroll_pats, limit),
        ).fetchall()
    except sqlite3.Error:
        return []
    out = [
        f"  recipe scroll: {name} — base value {value:g}"
        for name, value in rows
        if value is not None
    ]
    if total > limit:
        out.append(f"  (+{total - limit} more scrolls match — narrow the query for the rest)")
    return out


def _recipe_scroll_match(conn: sqlite3.Connection, query: str) -> tuple | None:
    """A recipe-scroll row for ``query`` ('Tailoring: <query>'), or None.

    Exact scroll-name match first (the query may already carry the prefix —
    then this is a no-op for the caller's exact lookup); else a LIKE over
    each known scroll prefix. Shortest name wins so a family query
    ('Forest Masquerade Mask') resolves the scroll, not a longer variant."""
    try:
        pats = [f"{p} {query}" for p in _RECIPE_SCROLL_PREFIXES]
        pats += [f"{p} %{query}%" for p in _RECIPE_SCROLL_PREFIXES]
        clause = " OR ".join("name LIKE ? ESCAPE '\\'" for _ in pats)
        return conn.execute(
            f"SELECT name, value FROM items WHERE {clause} ORDER BY LENGTH(name), name LIMIT 1",
            pats,
        ).fetchone()
    except sqlite3.Error:
        return None


def _stall_source_lines(conn: sqlite3.Connection, query: str) -> list[str]:
    """Where the item comes from / is spent (sources -> npcs/quests/recipes).

    Woe Coin is barter currency spent at Sven the Bleeder; a crafted gizmo is
    made from a recipe. Entries with no identifying field at all (raw
    ``itemTypeId``) are skipped — an unresolvable "source: Item via ?" line
    carries no information."""
    try:
        code = conn.execute(
            "SELECT code FROM items WHERE name = ? COLLATE NOCASE", (query,)
        ).fetchone()
        if code is None:
            pats = _item_name_like(query)
            clause = " OR ".join("name LIKE ?" for _ in pats)
            code = conn.execute(
                f"SELECT code FROM items WHERE {clause} ORDER BY LENGTH(name), name LIMIT 1",
                pats,
            ).fetchone()
        if code is None:
            return []
        rows = conn.execute(
            "SELECT entries FROM sources WHERE item_key = ? ORDER BY seq",
            (f"item_{code[0]}",),
        ).fetchall()
    except sqlite3.Error:
        return []
    out: list[str] = []
    for (entries,) in rows:
        try:
            e = json.loads(entries or "{}")
        except ValueError:
            e = {}
        kind = e.get("type") or "source"
        target = None
        if e.get("npc"):
            row = conn.execute("SELECT name FROM npcs WHERE key = ?", (e["npc"],)).fetchone()
            target = (row[0] if row else None) or e["npc"]
        elif e.get("questId"):
            row = conn.execute("SELECT name FROM quests WHERE id = ?", (e["questId"],)).fetchone()
            target = (row[0] if row else None) or str(e["questId"])
        elif e.get("recipeId"):
            row = conn.execute("SELECT name FROM recipes WHERE id = ?", (e["recipeId"],)).fetchone()
            target = (row[0] if row else None) or str(e["recipeId"])
        if target:
            out.append(f"source: {kind} via {target}")
    return out


def _stall_zero_sale_lines(store_path: str, query: str, base: str) -> str:
    """Zero-pricing fallback for section=stall: surface the CDN base value and
    where the item comes from / is spent, instead of dead-ending."""
    try:
        conn = _conn(store_path)
    except sqlite3.Error as exc:
        return f"player_state error: {exc}"
    try:
        lines: list[str] = []
        bv = _stall_item_base_value(conn, query)
        if bv:
            lines.append(bv)
        family = _recipe_scroll_family(conn, query)
        if len(family) > 1:
            # Family query spanning several scroll tiers: the single base-value
            # line above carries only one tier — list every matching scroll so
            # no tier's price is hidden (a lone scroll adds nothing).
            lines.append("matching recipe scrolls (per-tier vendor floors):")
            lines.extend(family)
        lines.append(f"{base} matching '{query}'.")
        source_lines = _stall_source_lines(conn, query)
        chat_lines = _chat_price_lines(conn, query)
        wo_lines = _work_order_lines(conn, query)
    finally:
        conn.close()
    if not source_lines:
        source_lines.append("No source or barter info found for it in the store either.")
    if wo_lines:
        lines.append(_WORK_ORDER_HEADER)
        lines.extend(wo_lines)
    if chat_lines:
        lines.append(_CHAT_PRICE_HEADER)
        lines.extend(chat_lines)
    return "\n".join(lines + source_lines)


@dataclasses.dataclass
class _StallTierState:
    """Per-item replay state for the baseline-seeded tier-stack fold."""

    tiers: list = dataclasses.field(default_factory=list)  # [qty, price|None], oldest first
    last_known_price: float | None = None
    first_action: str | None = None


def _stall_apply_added(state: _StallTierState, qty: int) -> None:
    # Negative carry means the log starts mid-history (sales before any
    # baseline); the next restock clears it so a fresh tier can take hold.
    if sum(q for q, _ in state.tiers) < 0:
        state.tiers.clear()
    state.tiers.append([qty, None])


def _stall_apply_pricing(state: _StallTierState, qty: int, price: float | None) -> None:
    # visible/configured is a listing-position snapshot. With no positive
    # tiers at all it seeds stock: priced → [qty, price] (the ask), unpriced
    # → [qty, None] (lists as UNPRICED, "snapshot has no price") instead of
    # vanishing. With existing stock, a priced snapshot prices up to qty
    # UNPRICED units front-to-back (splitting a partial tier); negative tiers
    # (unmatched sales) carry no stock, so they are skipped — pricing them
    # would invert the remainder (remaining -= negative grows it). With no
    # unpriced tier but existing priced stock, the last tier is re-priced as
    # a fallback (a visible with no fresh added still moves the ask). An
    # unpriced snapshot never moves the ask and never clobbers priced tiers.
    if price is None:
        if qty > 0 and not any(t[0] > 0 for t in state.tiers):
            state.tiers.append([qty, None])
        return
    remaining = qty
    matched = False
    i = 0
    while i < len(state.tiers) and remaining > 0:
        if state.tiers[i][1] is None and state.tiers[i][0] > 0:
            tier_qty = state.tiers[i][0]
            if tier_qty <= remaining:
                state.tiers[i][1] = price
                remaining -= tier_qty
                matched = True
                i += 1
            else:
                state.tiers[i][0] = tier_qty - remaining
                state.tiers.insert(i, [remaining, price])
                remaining = 0
                matched = True
        else:
            i += 1
    if not matched:
        if not any(t[0] > 0 for t in state.tiers):
            if qty > 0:
                state.tiers.append([qty, price])
        else:
            state.tiers[-1][1] = price


def _stall_apply_bought(state: _StallTierState, qty: int, price: float | None) -> None:
    # Deplete exact-price tiers first (deterministic for multi-price stock),
    # then front-to-back. Unmatched sales push a negative tier — a sale
    # without a known baseline, cleared by the next added.
    remaining = qty
    if price is not None:
        for tier in state.tiers:
            if remaining == 0:
                break
            if tier[1] is not None and abs(tier[1] - price) < 0.001 and tier[0] > 0:
                take = min(remaining, tier[0])
                tier[0] -= take
                remaining -= take
    for tier in state.tiers:
        if remaining == 0:
            break
        if tier[0] > 0:
            take = min(remaining, tier[0])
            tier[0] -= take
            remaining -= take
    if remaining > 0:
        state.tiers.append([-remaining, price])


def _stall_apply_removed(state: _StallTierState, qty: int) -> None:
    # LIFO depletion, back-to-front.
    remaining = qty
    for tier in reversed(state.tiers):
        if remaining == 0:
            break
        if tier[0] > 0:
            take = min(remaining, tier[0])
            tier[0] -= take
            remaining -= take


def _stall_finalize_tiers(state: _StallTierState) -> list:
    """Collapse same-price tiers (ascending, None last); fallback-price
    unpriced qty ONLY when no priced tier survived (added-but-never-priced
    stock whose only signal is a later sale)."""
    tiers = [t for t in state.tiers if t[0] > 0]
    by_price: dict[int, int] = {}
    unpriced = 0
    for qty, price in tiers:
        if price is None:
            unpriced += qty
        else:
            by_price[round(price * 1000)] = by_price.get(round(price * 1000), 0) + qty
    final = [[qty, scaled / 1000.0] for scaled, qty in sorted(by_price.items())]
    if unpriced > 0:
        if not final and state.last_known_price is not None:
            final.append([unpriced, state.last_known_price])
        else:
            final.append([unpriced, None])
    return final


def _stall_inventory_text(conn: sqlite3.Connection, item_likes: list[str]) -> str:
    """Currently-listed stall stock, glogger Inventory-tab semantics.

    Port of glogger's get_stall_inventory + aggregate_inventory_with_baselines
    (src-tauri/src/db/stall_tracker_commands.rs, src-tauri/src/stall_aggregations.rs):
    baselines from stall_inventory_baseline seed one priced tier per
    (owner, item) dated at recorded_at; ledger events at-or-before the
    baseline drop (the recount supersedes scrolled-out history); later events
    replay in (event_at ASC, id ASC) order with added / visible|configured /
    bought / removed / hid_item tier logic. Events scope to one owner (scoped
    by item_likes first, so a query naming one owner's item resolves); the
    ledger window is 100 days for history but post-baseline events and bought
    rows always ride along — SQL fetches those regardless of age and applies
    the window to unneeded history only, so an old post-baseline restock is
    never dropped. hid_item evicts the item's remaining tiers (the owner hid
    it from shoppers). Items with remaining > 0 list as qty@price tiers;
    remaining > 0 with no priced tier lists as unpriced (needs pricing);
    zero/negative remainders are OUT.
    """
    try:
        base_exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='stall_inventory_baseline'"
        ).fetchone()
        event_exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='stall_events'"
        ).fetchone()
    except sqlite3.Error as exc:
        return f"player_state error: {exc}"
    if not event_exists:
        return "No stall data in store (glogger play-history not ingested)."
    like_sql = ""
    params: list = []
    if item_likes:
        like_sql = " AND (" + " OR ".join("item LIKE ?" for _ in item_likes) + ")"
        params.extend(item_likes)
    try:
        owner_row = conn.execute(
            "SELECT DISTINCT owner FROM stall_events WHERE owner IS NOT NULL" + like_sql,
            params,
        ).fetchall()
        owners = sorted(r[0] for r in owner_row if r[0])
        owner = owners[0] if len(owners) == 1 else None
        if owner is None:
            if not owners:
                return (
                    "No stall inventory events matching the query."
                    if item_likes
                    else "No stall inventory events in store."
                )
            return "Multiple stall owners in store; narrow with query=<item>."
        baselines: dict[str, tuple] = {}
        if base_exists:
            bsql = (
                "SELECT item, quantity, price_unit, recorded_at FROM stall_inventory_baseline"
                " WHERE owner = ?1"
            )
            bparams: list = [owner]
            if item_likes:
                bsql += " AND (" + " OR ".join("item LIKE ?" for _ in item_likes) + ")"
                bparams.extend(params)
            for item, qty, price, rec in conn.execute(bsql, bparams).fetchall():
                if qty is None or qty < 0 or not rec or len(rec) < 10 or not item:
                    continue
                if item in baselines and not (rec > baselines[item][2]):
                    continue
                baselines[item] = (qty, price, rec)
        events_where = (
            "SELECT item, event_at, action, quantity, price_unit, price_total, id FROM stall_events"
            " WHERE owner = ? AND ignored = 0 AND item IS NOT NULL AND event_at IS NOT NULL"
            " AND action != 'unknown' AND action != 'collected'"
            " AND (action = 'bought' OR action = 'hid_item'"
            " OR event_at >= date('now', 'localtime', '-100 days')"
        )
        ev_params: list = [owner]
        if base_exists and baselines:
            base_items = ", ".join("?" for _ in baselines)
            events_where += (
                " OR (item IN (" + base_items + ") AND event_at > ("
                "SELECT recorded_at FROM stall_inventory_baseline"
                " WHERE owner = stall_events.owner AND item = stall_events.item"
                " ORDER BY recorded_at DESC LIMIT 1))"
            )
            ev_params.extend(baselines.keys())
        events_where += ")" + like_sql + " ORDER BY event_at ASC, id ASC"
        ev_params.extend(params)
        events = conn.execute(events_where, ev_params).fetchall()
    except sqlite3.Error as exc:
        return f"player_state error: {exc}"
    if not events and not baselines:
        if item_likes:
            return "No stall inventory events matching the query."
        return "No stall inventory events in store."
    by_item: dict[str, _StallTierState] = {}
    for item, (qty, price, _rec) in baselines.items():
        state = by_item.setdefault(item, _StallTierState())
        state.tiers.clear()
        if qty > 0:
            state.tiers.append([qty, price])
            if price is not None:
                state.last_known_price = price
        state.first_action = "baseline"
    for item, at, action, qty, price_unit, _price_total, _eid in events:
        if item in baselines and at <= baselines[item][2]:
            continue
        state = by_item.setdefault(item, _StallTierState())
        if state.first_action is None:
            state.first_action = action
        qty = qty or 0
        if action == "added":
            _stall_apply_added(state, qty)
        elif action in ("visible", "configured"):
            _stall_apply_pricing(state, qty, price_unit)
            if price_unit is not None:
                state.last_known_price = price_unit
        elif action == "bought":
            _stall_apply_bought(state, qty, price_unit)
            if price_unit is not None:
                state.last_known_price = price_unit
        elif action == "removed":
            _stall_apply_removed(state, qty)
        elif action == "hid_item":
            # The owner hid the item from shoppers: evict the remaining tiers
            # (a later added/visible restock re-lists it).
            state.tiers.clear()
        # unknown/collected/shop_tag/hire_stall/visitor_note carry no stock
        # delta (already filtered above except the ledger-note kinds, which
        # are ignored here).
        state.tiers = [t for t in state.tiers if t[0] != 0]
    listed: list[tuple[str, int, list]] = []
    unpriced: list[tuple[str, int, str]] = []
    for item in sorted(by_item):
        state = by_item[item]
        final = _stall_finalize_tiers(state)
        qty = sum(q for q, _ in final)
        if qty <= 0:
            continue
        priced = [(q, p) for q, p in final if p is not None]
        if priced:
            listed.append((item, qty, final))
        elif state.first_action in ("visible", "configured", "baseline"):
            unpriced.append((item, qty, "snapshot has no price"))
        else:
            unpriced.append((item, qty, "added, never priced"))
    lines = [
        (
            "YOUR OWN stall inventory right now (baseline-seeded tier replay, 100-day ledger window"
            " — not a market sample):"
        )
    ]
    if listed:
        unit = "item" if len(listed) == 1 else "items"
        lines.append(f"CURRENTLY LISTED ({len(listed)} {unit}):")
        for item, _qty, tiers in listed:
            bits = ", ".join(
                f"{q}@{(p if p is None else f'{p:g}')}" for q, p in tiers if p is not None
            )
            mixed = next((q for q, p in tiers if p is None), None)
            suffix = f" (+{mixed} unpriced)" if mixed else ""
            lines.append(f"  {item} x{sum(q for q, _ in tiers)} @ {bits} each{suffix}")
    else:
        lines.append("nothing currently listed with a known price.")
    if unpriced:
        unit = "item" if len(unpriced) == 1 else "items"
        lines.append(f"UNPRICED — needs pricing ({len(unpriced)} {unit}):")
        lines.extend(f"  {item} x{qty} ({reason})" for item, qty, reason in unpriced)
    return "\n".join(lines)


def _player_state(store_path: str, args: dict) -> str:
    section = _text_arg(args, "section", "summary").lower()
    query = _text_arg(args, "query")
    try:
        conn = _conn(store_path)
    except sqlite3.Error as exc:
        return f"player_state error: {exc}"
    try:
        chars = [
            r[0]
            for r in conn.execute(
                "SELECT DISTINCT character FROM char_reports ORDER BY character"
            ).fetchall()
        ]
    except sqlite3.Error as exc:
        conn.close()
        return f"player_state error: {exc}"
    if not chars:
        conn.close()
        return "No session data in store."
    if len(chars) > 1:
        wanted = _text_arg(args, "character")
        if wanted in chars:
            character = wanted
        elif section in ("stall", "stall_inventory"):
            # The stall ledger is keyed by glogger owner, not by sheet
            # character: default to the stall owner instead of hard-failing.
            # DISTINCT owner is one row-scan over a small table; a store with
            # several owners keeps the explicit-choice error below.
            try:
                owners = [
                    r[0]
                    for r in conn.execute(
                        "SELECT DISTINCT owner FROM stall_events WHERE owner IS NOT NULL"
                    ).fetchall()
                    if r[0]
                ]
            except sqlite3.Error:
                owners = []
            if len(owners) == 1 and owners[0] in chars:
                character = owners[0]
            else:
                conn.close()
                return "Multiple characters in store; pass character= one of: " + ", ".join(chars)
        else:
            conn.close()
            return "Multiple characters in store; pass character= one of: " + ", ".join(chars)
    else:
        character = chars[0]

    # The newest row for a character is usually a Storage dump (no Skills key);
    # ability/skill/currency answers need the latest CharacterSheet report.
    # Fall back to the newest row when no sheet exists (minimal fixtures).
    row = conn.execute(
        "SELECT report, ts FROM char_reports WHERE character = ?"
        " AND json_extract(report, ?) = 'CharacterSheet' ORDER BY ts DESC LIMIT 1",
        (character, "$.Report"),
    ).fetchone()
    if row is None:
        row = conn.execute(
            "SELECT report, ts FROM char_reports WHERE character = ? ORDER BY ts DESC LIMIT 1",
            (character,),
        ).fetchone()
    if not row:
        conn.close()
        return f"No report found for {character}."
    report = json.loads(row[0])
    ts = row[1]
    # Every section below reads `report` (in memory) or opens its own handle —
    # release the char_reports connection here so no return path leaks it.
    conn.close()

    def skills_text() -> str:
        sk = report.get("Skills") or {}
        parts = []
        for name, v in sorted(sk.items(), key=lambda kv: -(kv[1] or {}).get("Level", 0)):
            lvl = (v or {}).get("Level")
            bonus = (v or {}).get("BonusLevels") or 0
            parts.append(f"{name} {lvl}(+{bonus})")
        return f"{len(parts)} skills (ts {ts}):\n" + ", ".join(parts)

    def currencies_text() -> str:
        cur = report.get("Currencies") or {}
        parts = [f"{k.lower()} {v}" for k, v in sorted(cur.items()) if v]
        return f"currencies (ts {ts}): " + (", ".join(parts) or "none")

    def summary_text() -> str:
        sk = report.get("Skills") or {}
        top = sorted(sk.items(), key=lambda kv: -(kv[1] or {}).get("Level", 0))[:10]
        cur = report.get("Currencies") or {}
        currencies = ", ".join(f"{k.lower()} {v}" for k, v in sorted(cur.items()) if v)
        aq = report.get("ActiveQuests") or []
        cq = report.get("CompletedQuests") or []
        lines = [
            f"character {character} (server {report.get('ServerName')}, ts {ts})",
            "top skills by level: "
            + ", ".join(
                f"{n} {(v or {}).get('Level')}(+{(v or {}).get('BonusLevels') or 0})"
                for n, v in top
            ),
            "currencies: " + (currencies or "none"),
            f"{len(aq)} active quests, {len(cq)} completed quests",
        ]
        return "\n".join(lines)

    if section == "abilities":
        # Known-ability audit. The known list lives ONLY in the CharacterSheet
        # dump (char_reports.report -> Skills[<skill>].Abilities); game_state
        # tables carry levels, not ability lists. Non-skill abilities (e.g.
        # CharmRat) are bucketed under the pseudo-skill "Unknown" — audit a
        # skill's family across BOTH buckets. abilities.level_req is not a
        # reliable known-gate (shrine/riddle unlocks like TameBear carry
        # level_req=1 but still need their unlock event).
        skill = _text_arg(args, "skill")
        if not skill:
            return "player_state abilities error: missing required argument 'skill'."
        try:
            conn2 = _conn(store_path)
        except sqlite3.Error as exc:
            return f"player_state error: {exc}"
        rows = conn2.execute(
            "SELECT internal_name, name, level FROM abilities"
            " WHERE skill = ? COLLATE NOCASE OR REPLACE(skill, ' ', '') = ?"
            " COLLATE NOCASE ORDER BY level, name",
            (skill, skill.replace(" ", "")),
        ).fetchall()
        conn2.close()
        if not rows:
            return f"player_state abilities error: no CDN ability family '{skill}'."
        # Sheet keys have no spaces ('AnimalHandling'); try the literal key
        # first, then the space-stripped form.
        skills = report.get("Skills") or {}
        sheet = skills.get(skill) or skills.get(skill.replace(" ", "")) or {}
        known = set(sheet.get("Abilities") or [])
        # Non-skill abilities (CharmRat, tool uses) are bucketed under the
        # pseudo-skill "Unknown". They are NOT part of this skill's family:
        # count them separately instead of folding them into the diff (they
        # would otherwise all show as 'not in CDN' noise).
        unknown_bucket = (skills.get("Unknown") or {}).get("Abilities") or []
        level = sheet.get("Level") or 0
        bonus = sheet.get("BonusLevels") or 0
        if not known:
            return (
                f"No known-ability list in the character sheet for {skill}"
                f" (ts {ts}). The CharacterSheet export carries"
                " Skills[skill].Abilities; this dump predates it."
            )
        cdn = {il: (n, float(lr or 0)) for il, n, lr in rows}
        have = sorted((cdn[i][0], cdn[i][1], i) for i in known if i in cdn)
        sheet_only = sorted(i for i in known if i not in cdn)
        missing = [(float(lr), n, il) for il, (n, lr) in cdn.items() if il not in known]
        missing.sort()
        lines = [
            f"{skill} abilities (sheet ts {ts}, level {level} +{bonus}):",
            f"known in this family: {len(have)} | missing: {len(missing)}"
            + (f" | sheet-only internals: {len(sheet_only)}" if sheet_only else ""),
            "KNOWN: " + ", ".join(_n for _n, _lr, _i in have),
        ]
        if unknown_bucket:
            # Non-skill abilities the sheet KNOWS (CharmRat, tool uses, quest
            # tricks). They are real known abilities — surfaced so the model
            # never dismisses them as noise; capped at 40 names.
            names = ", ".join(unknown_bucket[:40])
            more = f" (+{len(unknown_bucket) - 40} more)" if len(unknown_bucket) > 40 else ""
            lines.append(f"KNOWN non-skill abilities (Unknown bucket): {names}{more}")
        if missing:
            lines.append("MISSING (name [internal] — unlock level):")
            lines.extend(f"- {n} [{il}] ({lr:.0f})" for lr, n, il in missing)
        return "\n".join(lines)

    if section == "summary":
        return summary_text()
    if section == "skills":
        return skills_text()
    if section == "currencies":
        return currencies_text()
    if section == "quests":
        aq = report.get("ActiveQuests") or []
        cq = report.get("CompletedQuests") or []
        aqs = ", ".join(aq[:40]) + (f" (+{len(aq) - 40} more)" if len(aq) > 40 else "")
        cqs = ", ".join(cq[:40]) + (f" (+{len(cq) - 40} more)" if len(cq) > 40 else "")
        return f"active ({len(aq)}): {aqs}\ncompleted ({len(cq)}): {cqs}"
    if section == "favor":
        npcs = report.get("NPCs") or {}
        rows = [
            (name, v.get("FavorLevel"))
            for name, v in npcs.items()
            if isinstance(v, dict) and v.get("FavorLevel") and v["FavorLevel"] != "Neutral"
        ]
        rows.sort(key=lambda kv: kv[1] or "")
        head = ", ".join(f"{n} [{f}]" for n, f in rows[:60])
        more = f" (+{len(rows) - 60} more)" if len(rows) > 60 else ""
        return f"{len(rows)} NPCs with non-Neutral favor (ts {ts}): {head}{more}"
    if section == "items":
        # player_items rows come from Storage dumps (their own ts), not the
        # CharacterSheet row above — label with the items' own recency.
        try:
            conn2 = _conn(store_path)
        except sqlite3.Error as exc:
            return f"player_state error: {exc}"
        try:
            if query:
                like = f"%{query}%"
                rows = conn2.execute(
                    "SELECT type_id, name, rarity, storage, stack, value"
                    " FROM player_items WHERE character = ? AND (name LIKE ? OR report LIKE ?)"
                    " ORDER BY storage, name LIMIT 50",
                    (character, like, like),
                ).fetchall()
            else:
                rows = conn2.execute(
                    "SELECT type_id, name, rarity, storage, stack, value"
                    " FROM player_items WHERE character = ?"
                    " ORDER BY storage, name LIMIT 50",
                    (character,),
                ).fetchall()
            items_ts = conn2.execute(
                "SELECT MAX(ts) FROM player_items WHERE character = ?", (character,)
            ).fetchone()[0]
        except sqlite3.Error as exc:
            return f"player_state error: {exc}"
        finally:
            conn2.close()
        if not rows:
            return f"No items matching '{query}'."
        body = _md_table(["type_id", "name", "rarity", "storage", "stack", "value"], rows)
        return f"{len(rows)} item rows (ts {items_ts}):\n{body}"

    if section == "stall":
        # Own-stall sale history. stall_events is the glogger-mirrored ledger
        # of the player's OWN shop — the only stall source in the store, so
        # every price here is from the player's own listings/sales, never an
        # observed market price. 'bought' rows are realized prices; visible/
        # configured rows are asking prices that may not have sold. Report
        # each sale individually — never average sold prices into one number.
        item_likes = _item_name_like(query) if query else []
        try:
            conn2 = _conn(store_path)
        except sqlite3.Error as exc:
            return f"player_state error: {exc}"
        try:
            exists = conn2.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='stall_events'"
            ).fetchone()
            if not exists:
                return "No stall data in store (glogger play-history not ingested)."
            sql = (
                "SELECT item, event_at, action, player, quantity, price_unit,"
                " price_total FROM stall_events WHERE ignored = 0"
            )
            params: list = []
            if item_likes:
                sql += " AND (" + " OR ".join("item LIKE ?" for _ in item_likes) + ")"
                params.extend(item_likes)
            sql += " ORDER BY COALESCE(event_at, event_timestamp) DESC LIMIT 120"
            rows = conn2.execute(sql, params).fetchall()
            base_line = _stall_item_base_value(conn2, query) if query else None
            source_lines = _stall_source_lines(conn2, query) if query else []
            chat_lines = _chat_price_lines(conn2, query) if query else []
            wo_lines = _work_order_lines(conn2, query) if query else []
        finally:
            conn2.close()
        if not rows:
            if not query:
                return "No stall events in store."
            # Query has no stall history: fall through to the zero-sale
            # sources branch (e.g. Woe Coin is barter currency — spent at an
            # NPC, never stall-priced) instead of dead-ending.
            return _stall_zero_sale_lines(store_path, query, base="No stall events")

        def _price(v) -> str:
            return f"{v:g}"

        sold = [r for r in rows if r[2] == "bought" and r[5] is not None]
        asking = [r for r in rows if r[2] in ("visible", "configured") and r[5] is not None]
        lines = [
            (
                "stall_events = YOUR OWN stall ledger: the prices below come from"
                " your own listings and sales, not a market sample (other players'"
                " asking prices appear only as CHAT PRICE MENTIONS, when any match)."
            )
        ]
        if base_line:
            lines.append(base_line)
        lines.extend(source_lines)
        if wo_lines:
            lines.append(_WORK_ORDER_HEADER)
            lines.extend(wo_lines)
        if sold:
            lines.append(f"SOLD ({len(sold)} sales, oldest first):")
            for item, ea, _a, buyer, qty, pu, pt in reversed(sold):
                lines.append(
                    f"  {ea} | {item} x{qty} @ {_price(pu)} each = {_price(pt or 0)}"
                    f" | buyer {buyer}"
                )
        else:
            lines.append("no sales recorded" + (f" for '{query}'" if query else ""))
        if asking:
            lines.append(
                f"ASKING ({len(asking[:40])} listing events, oldest first —"
                " asking prices, may be unsold):"
            )
            for item, ea, action, _buyer, qty, pu, _pt in reversed(asking[:40]):
                lines.append(f"  {ea} | {item} x{qty} @ {_price(pu)} each ({action})")
        if len(rows) >= 120:
            lines.append(
                "(showing the 120 most recent events only — for totals/aggregates"
                " over ALL history run sql_query, e.g."
                " SELECT item, COUNT(*), SUM(price_total) FROM stall_events"
                " WHERE action='bought' GROUP BY item ORDER BY 3 DESC)"
            )
        if chat_lines:
            lines.append(_CHAT_PRICE_HEADER)
            lines.extend(chat_lines)
        if not sold and not asking and query:
            return _stall_zero_sale_lines(store_path, query, base="no stall pricing")
        return "\n".join(lines)

    if section == "stall_inventory":
        # CURRENTLY LISTED fold over the own-stall ledger (additive to
        # section=stall's event history — that contract is unchanged): the
        # latest visible/configured snapshot per item minus later
        # bought/removed plus later added. Shares the stall multi-character
        # owner default above; the sheet report is irrelevant here.
        item_likes = _item_name_like(query) if query else []
        try:
            conn2 = _conn(store_path)
        except sqlite3.Error as exc:
            return f"player_state error: {exc}"
        try:
            exists = conn2.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='stall_events'"
            ).fetchone()
            if not exists:
                return "No stall data in store (glogger play-history not ingested)."
            out = _stall_inventory_text(conn2, item_likes)
        finally:
            conn2.close()
        return out

    return (
        "player_state error: unknown section "
        f"'{section}'. Use: summary, skills, currencies, quests, favor, items, stall, stall_inventory, abilities."
    )


def execute_tool(
    store_path: str,
    name: str,
    args: dict,
    corpus: str = "full",
) -> str:
    """Run one tool call and return LLM-facing markdown (errors are strings)."""
    try:
        args = dict(args or {})
    except (TypeError, ValueError):
        return f"Tool '{name}' error: args must be an object."
    if name == "sql_query":
        return _sql_query(store_path, args)
    if name == "find_entities":
        return _find_entities(store_path, args)
    if name == "get_page":
        return _get_page(store_path, args)
    if name == "corpus_search":
        return _corpus_search(store_path, args, corpus=corpus)
    if name == "corpus_get_doc":
        return _corpus_get_doc(store_path, args)
    if name == "player_state":
        return _player_state(store_path, args)
    return _UNKNOWN.format(name=name)
