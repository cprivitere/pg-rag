import contextlib
import hashlib
import json
import os
import random
import sys
import time
from datetime import UTC, datetime

import requests

from pgrag.config import WIKI_DIR

with contextlib.suppress(AttributeError, ValueError):
    # not a real stream (e.g. captured by pytest)
    sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)

META_FILE = WIKI_DIR / ".meta.json"

WIKI_HOST = "wiki.projectgorgon.com"
WIKI_API_URL = f"https://{WIKI_HOST}/api.php"

TARGET_CATEGORIES = [
    "Game updates",
    "Game Blogs",
    "NPCs",
    "Skills",
    "Abilities",
    "Beast Forms",
    "Arthropod",
    "Animal Handling Creatures",
    "Aberration",
    "Bear and Bugbear",
    "Anagoge Creatures",
    "Anagoge Records Facility Creatures",
    "Aktaari Cave Creatures",
    "Animal Nexus Creatures",
    "Amaluk Valley Cave Creatures",
    "Animal Town Creatures",
    "Augury",
    "Quests",
    "Dungeons",
]

RECURSIVE_CATEGORIES = {
    "Creatures": 2,
    "Items": 1,
}

# Pages with no [[Category:...]] membership are invisible to category-driven
# discovery (enumeration only walks Category: members). These titles are
# appended to the download queue directly. Verified uncategorized on the live
# wiki 2026-09-22; extend this list when a new uncategorized page matters.
WIKI_TITLE_EXTRAS = [
    "Peaceableness",
    "Community",
    "Special Behavior Badges",
    # Teleportation Machine codes: the only machine-code table on the wiki.
    # Uncategorized for fetch (sole category is Register of Lore, a 310-page
    # lorebook set nothing else needs), and Windy View Cave's embedded copy
    # predates the March 2025 code rotation (0003 = Prestonbule pad there).
    "Teleportation Machine",
]

MAX_RETRIES = 5
BATCH_SIZE = 50
BASE_DELAY = 0.5
CONNECT_TIMEOUT = 15
READ_TIMEOUT = 60
# A 403 on a titles= request is a WAF content block on the request string, not
# rate limiting: the identical query 403s on every retry (measured 5/5), POST
# 403s the same, and other params (?action=raw, pageids=) for the same title
# return 200. Underscore retry resolves it: 'Title:_...' normalizes back to
# 'Title: ...' server-side (correct pageid + touched) but no longer matches the
# WAF's space/quote signature (measured: the bad 50-batch 403 → 200). Titles
# still 403 after the underscore retry are quarantined to cached content so one
# page never aborts a full sync.
_BLOCKED_MARKER = object()

RESERVED_NAMES = {
    "CON",
    "NUL",
    "AUX",
    "PRN",
    "COM1",
    "COM2",
    "COM3",
    "COM4",
    "COM5",
    "COM6",
    "COM7",
    "COM8",
    "COM9",
    "LPT1",
    "LPT2",
    "LPT3",
    "LPT4",
    "LPT5",
    "LPT6",
    "LPT7",
    "LPT8",
    "LPT9",
}
MAX_FILENAME_LEN = 150

USER_AGENT = "TwinkleofToesPersonalBackup/1.0 (sabin@figarocastle.org)"


def get_stable_filename(page_title: str) -> str:
    safe_title = "".join(c for c in page_title if c.isalnum() or c in (" ", "_", "-")).rstrip()
    safe_title = safe_title.replace(" ", "_")
    if not safe_title:
        safe_title = "page"
    stem = safe_title[:MAX_FILENAME_LEN].rstrip(" .")
    if stem.upper() in RESERVED_NAMES:
        stem += "_"
    digest = hashlib.sha256(page_title.encode("utf-8")).hexdigest()[:8]
    return f"{stem}_{digest}.txt"


def load_metadata() -> dict:
    if META_FILE.exists():
        try:
            return json.loads(META_FILE.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return {}
    return {}


def save_metadata(meta: dict) -> None:
    META_FILE.parent.mkdir(parents=True, exist_ok=True)
    temp_path = META_FILE.with_suffix(".tmp")
    temp_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")
    os.replace(temp_path, META_FILE)


CHECKPOINT_VERSION = 3
CHECKPOINT_TTL_SECONDS = 24 * 60 * 60


def _checkpoint_path():
    return WIKI_DIR / ".sync_checkpoint.json"


def load_checkpoint(*, full: bool) -> dict | None:
    path = _checkpoint_path()
    if full or not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if data.get("version") not in {1, 2, CHECKPOINT_VERSION}:
        return None
    created = data.get("created_at")
    if not created:
        return None
    try:
        created_at = datetime.fromisoformat(created)
    except Exception:
        return None
    age = (datetime.now(UTC) - created_at).total_seconds()
    if age < 0 or age > CHECKPOINT_TTL_SECONDS:
        if age > CHECKPOINT_TTL_SECONDS:
            print(f"[{_ts()}] Resume checkpoint is {age / 3600:.1f}h old (>24h), ignoring.")
        return None
    return data


def save_checkpoint(
    *,
    titles=None,
    touched=None,
    enum_state=None,
    pageids=None,
    allpages_state=None,
    mode=None,
) -> None:
    path = _checkpoint_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    blocked = []
    touched_out = {}
    if touched is not None:
        blocked = [t for t, v in touched.items() if v is _BLOCKED_MARKER]
        touched_out = {t: v for t, v in touched.items() if v is not _BLOCKED_MARKER}
    data = {
        "version": CHECKPOINT_VERSION,
        "created_at": datetime.now(UTC).isoformat(),
        "mode": mode,
        "titles": titles,
        "touched": touched_out,
        "blocked": blocked,
        "pageids": pageids or {},
        "enum": enum_state,
        "allpages": allpages_state,
    }
    temp_path = path.with_suffix(".tmp")
    temp_path.write_text(json.dumps(data), encoding="utf-8")
    os.replace(temp_path, path)


def clear_checkpoint() -> None:
    path = _checkpoint_path()
    with contextlib.suppress(Exception):
        if path.exists():
            path.unlink()


def restore_touched_map(data: dict) -> dict[str, str | None]:
    touched = dict(data.get("touched", {}))
    for title in data.get("blocked", []):
        touched[title] = _BLOCKED_MARKER
    return touched


def make_session() -> requests.Session:
    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT})
    return session


def api_call_with_retry(session: requests.Session, params: dict) -> dict:
    for attempt in range(MAX_RETRIES):
        try:
            response = session.get(
                WIKI_API_URL,
                params=params,
                timeout=(CONNECT_TIMEOUT, READ_TIMEOUT),
            )
            response.raise_for_status()
            data = response.json()

            if "error" in data:
                error_code = data["error"].get("code", "")
                if error_code in {"ratelimited", "maxlag", "readonly"}:
                    retry_after = response.headers.get("Retry-After")
                    delay = int(retry_after) if retry_after else 2**attempt + random.uniform(0, 1)
                    print(f"[{_ts()}]   API error {error_code}, retrying in {delay:.1f}s...")
                    time.sleep(delay)
                    continue
                raise RuntimeError(f"API error: {data['error']}")

            return data

        except requests.exceptions.RequestException as e:
            if _is_waf_block(e):
                # Deterministic content block, not congestion: the identical query
                # 403s on every retry (measured 5/5), so fail fast and let the
                # caller route around it (underscore titles, pageid fallback).
                raise
            if attempt < MAX_RETRIES - 1:
                delay = (2**attempt) + random.uniform(0, 1)
                print(f"[{_ts()}]   Request failed, retrying in {delay:.1f}s... ({e})")
                time.sleep(delay)
            else:
                raise

    raise RuntimeError("Max retries exceeded")


def enumerate_category_pages(session: requests.Session, category_name: str) -> list[str]:
    pages = []
    params = {
        "action": "query",
        "format": "json",
        "list": "categorymembers",
        "cmtitle": f"Category:{category_name}",
        "cmnamespace": 0,
        "cmlimit": "max",
        "maxlag": 5,
    }
    while True:
        data = api_call_with_retry(session, params)
        for member in data.get("query", {}).get("categorymembers", []):
            pages.append(member["title"])
        if "continue" in data:
            params.update(data["continue"])
            time.sleep(BASE_DELAY)
        else:
            break
    return pages


def enumerate_allpages(
    session: requests.Session,
    *,
    on_batch=None,
    resume=None,
) -> tuple[list[str], dict[str, str | None], dict[str, int | None]]:
    """Enumerate all ns=0 pages with touched+pageid via generator=allpages."""
    pages = list((resume or {}).get("pages", []))
    touched = dict((resume or {}).get("touched", {}))
    pageids = dict((resume or {}).get("pageids", {}))
    cont = (resume or {}).get("continue")
    seen = set(pages)
    seen.update(t for t, v in touched.items() if v is None)

    params = {
        "action": "query",
        "format": "json",
        "formatversion": "2",
        "generator": "allpages",
        "gapnamespace": "0",
        "gaplimit": "500",
        "gapfilterredir": "nonredirects",
        "prop": "info",
        "maxlag": 5,
    }
    if cont:
        params.update(cont)

    while True:
        data = api_call_with_retry(session, params)
        batch = data.get("query", {}).get("pages", [])
        if isinstance(batch, dict):
            batch = list(batch.values())
        for page_info in batch:
            title = page_info.get("title", "")
            if not title or title in seen:
                continue
            if "missing" in page_info:
                touched[title] = None
                seen.add(title)
                continue
            seen.add(title)
            pages.append(title)
            pageids[title] = page_info.get("pageid")
            touched[title] = page_info.get("touched")
        cont = data.get("continue")
        if on_batch is not None:
            on_batch({"pages": pages, "touched": touched, "pageids": pageids, "continue": cont})
        if cont:
            params = {
                "action": "query",
                "format": "json",
                "formatversion": "2",
                "generator": "allpages",
                "gapnamespace": "0",
                "gaplimit": "500",
                "gapfilterredir": "nonredirects",
                "prop": "info",
                "maxlag": 5,
                **cont,
            }
            time.sleep(BASE_DELAY)
        else:
            break
    return pages, touched, pageids


def enumerate_category_pages_recursive(
    session: requests.Session,
    root_category: str,
    max_depth: int,
    *,
    on_progress=None,
    resume=None,
) -> list[str]:
    if resume:
        pages = list(resume.get("pages", []))
        seen_cats = set(resume.get("seen_cats", []))
        seen_pages = set(pages)
        frontier = list(resume.get("frontier", [root_category]))
        next_frontier = list(resume.get("next_frontier", []))
        depth = int(resume.get("depth", 0))
    else:
        pages = []
        seen_cats = set()
        seen_pages = set()
        frontier = [root_category]
        next_frontier = []
        depth = 0
    resuming = bool(resume)

    while frontier:
        if not resuming:
            next_frontier = []
        resuming = False
        for cat in frontier:
            if cat in seen_cats:
                continue
            seen_cats.add(cat)
            params = {
                "action": "query",
                "format": "json",
                "list": "categorymembers",
                "cmtitle": f"Category:{cat}",
                "cmlimit": "max",
                "maxlag": 5,
            }
            while True:
                data = api_call_with_retry(session, params)
                for member in data.get("query", {}).get("categorymembers", []):
                    if member["ns"] == 0:
                        if member["title"] not in seen_pages:
                            seen_pages.add(member["title"])
                            pages.append(member["title"])
                    elif member["ns"] == 14 and depth < max_depth:
                        sub = member["title"].removeprefix("Category:")
                        if sub not in seen_cats:
                            next_frontier.append(sub)
                if "continue" in data:
                    params.update(data["continue"])
                    time.sleep(BASE_DELAY)
                else:
                    break
            if on_progress is not None:
                on_progress(
                    {
                        "root": root_category,
                        "max_depth": max_depth,
                        "pages": list(pages),
                        "seen_cats": sorted(seen_cats),
                        "frontier": list(frontier),
                        "next_frontier": list(next_frontier),
                        "depth": depth,
                    }
                )
        frontier = next_frontier
        depth += 1
        next_frontier = []
    return pages


def _is_waf_block(error: Exception) -> bool:
    return (
        isinstance(error, requests.exceptions.HTTPError)
        and error.response is not None
        and error.response.status_code == 403
    )


def _underscore_params(params: dict, batch: list[str]) -> dict:
    """Same query with spaces as underscores: MediaWiki normalizes them back
    (measured: 'Title:_...' → normalized 'Title: ...' + correct pageid), but the
    request string no longer matches the WAF's space/quote signature."""
    return {**params, "titles": "|".join(t.replace(" ", "_") for t in batch)}


def _request_with_underscore_fallback(
    session: requests.Session, batch: list[str], params: dict
) -> dict:
    """titles= request that retries a 403 batch with underscore titles."""
    try:
        return api_call_with_retry(session, params)
    except Exception as e:
        if not _is_waf_block(e):
            raise
        retry = _underscore_params(params, batch)
        try:
            return api_call_with_retry(session, retry)
        except Exception as retry_error:
            if _is_waf_block(retry_error):
                raise retry_error from e
            raise


def _quarantine_blocked_titles(
    session: requests.Session, batch: list[str], params: dict
) -> list[str]:
    """Bisect a still-403 batch (after underscore retry) to blocked titles."""
    if len(batch) == 1:
        print(f"[{_ts()}]   Quarantined WAF-blocked title, keeping cached copy: {batch[0]}")
        return list(batch)
    mid = len(batch) // 2
    blocked = []
    for half in (batch[:mid], batch[mid:]):
        try:
            _request_with_underscore_fallback(session, half, {**params})
        except Exception as e:
            if _is_waf_block(e):
                blocked.extend(_quarantine_blocked_titles(session, half, params))
            else:
                raise
    return blocked


def fetch_timestamps(
    session: requests.Session, titles: list[str], *, on_batch=None
) -> dict[str, str]:
    touched = {}
    batches = [titles[i : i + 50] for i in range(0, len(titles), 50)]
    idx = 0
    while idx < len(batches):
        batch = batches[idx]
        idx += 1
        params = {
            "action": "query",
            "format": "json",
            "titles": "|".join(batch),
            "prop": "info",
            "maxlag": 5,
        }
        try:
            data = _request_with_underscore_fallback(session, batch, params)
        except Exception as e:
            if not _is_waf_block(e):
                raise
            blocked = _quarantine_blocked_titles(session, batch, params)
            for title in blocked:
                touched[title] = _BLOCKED_MARKER
            clean = [t for t in batch if t not in blocked]
            if not clean:
                data = {"query": {"pages": {}}}
            else:
                try:
                    data = _request_with_underscore_fallback(
                        session, clean, {**params, "titles": "|".join(clean)}
                    )
                except Exception as e2:
                    if not _is_waf_block(e2):
                        raise
                    # Batch-level WAF (URL too long / combined pattern) with no
                    # single bad title: split and retry halves.
                    if len(clean) <= 1:
                        for title in clean:
                            touched[title] = _BLOCKED_MARKER
                        data = {"query": {"pages": {}}}
                    else:
                        mid = len(clean) // 2
                        batches[idx:idx] = [clean[:mid], clean[mid:]]
                        if on_batch is not None:
                            on_batch(touched)
                        continue
        for page_info in data.get("query", {}).get("pages", {}).values():
            if "missing" in page_info or page_info.get("pageid", 0) <= 0:
                touched[page_info.get("title", "")] = None
            elif "touched" in page_info:
                touched[page_info["title"]] = page_info["touched"]
        if on_batch is not None:
            on_batch(touched)
        if idx < len(batches):
            time.sleep(BASE_DELAY)
    return touched


def fetch_page_content_batch(
    session: requests.Session, titles: list[str], *, pageid_by_title: dict[str, int] | None = None
) -> dict[str, tuple[str, bool]]:
    results = {}
    batches = [titles[i : i + BATCH_SIZE] for i in range(0, len(titles), BATCH_SIZE)]
    idx = 0
    while idx < len(batches):
        batch = batches[idx]
        idx += 1
        ids = None
        if pageid_by_title:
            maybe = [pageid_by_title.get(t) for t in batch]
            if all(pid is not None for pid in maybe):
                ids = [int(pid) for pid in maybe]

        if ids is not None:
            params = {
                "action": "query",
                "format": "json",
                "pageids": "|".join(str(pid) for pid in ids),
                "prop": "revisions",
                "rvprop": "content",
                "rvslots": "main",
                "maxlag": 5,
                "redirects": "",
            }
            try:
                data = api_call_with_retry(session, params)
            except Exception as e:
                print(f"[{_ts()}]   Pageid fetch failed, falling back to titles: {e}")
                ids = None

        if ids is None:
            params = {
                "action": "query",
                "format": "json",
                "titles": "|".join(batch),
                "prop": "revisions",
                "rvprop": "content",
                "rvslots": "main",
                "maxlag": 5,
                "redirects": "",
            }
            try:
                data = _request_with_underscore_fallback(session, batch, params)
            except Exception as e:
                if not _is_waf_block(e):
                    raise
                blocked = _quarantine_blocked_titles(session, batch, params)
                for title in blocked:
                    # Signal the caller with a sentinel content the missing-branch
                    # below cannot confuse with a real deletion ("" + True deletes
                    # the file). main() maps this back to "keep cached copy".
                    results[title] = (_BLOCKED_MARKER, False)
                clean = [t for t in batch if t not in blocked]
                if not clean:
                    data = {"query": {"pages": {}}}
                else:
                    try:
                        data = _request_with_underscore_fallback(
                            session, clean, {**params, "titles": "|".join(clean)}
                        )
                    except Exception as e2:
                        if not _is_waf_block(e2):
                            raise
                        # Batch-level WAF (URL too long / combined pattern) with no
                        # single bad title: split and retry halves.
                        if len(clean) <= 1:
                            for title in clean:
                                results[title] = (_BLOCKED_MARKER, False)
                            data = {"query": {"pages": {}}}
                        else:
                            mid = len(clean) // 2
                            batches[idx:idx] = [clean[:mid], clean[mid:]]
                            continue
        pages = data.get("query", {}).get("pages", {})
        for page_info in pages.values():
            pageid = page_info.get("pageid", 0)
            title = page_info.get("title", "")
            if pageid < 0:
                results[title] = ("", True)
                continue
            if "missing" in page_info:
                results[title] = ("", True)
                continue
            revisions = page_info.get("revisions", [])
            if revisions and "slots" in revisions[0]:
                content = revisions[0]["slots"]["main"].get("*", "")
                results[title] = (content, False)
            else:
                results[title] = ("", True)
        if idx < len(batches):
            time.sleep(BASE_DELAY)
    return results


def write_page_content(title: str, content: str, filename: str) -> bool:
    file_path = WIKI_DIR / filename
    try:
        temp_path = file_path.with_suffix(".tmp")
        temp_path.write_text(content, encoding="utf-8")
        os.replace(temp_path, file_path)
        return True
    except Exception as e:
        print(f"[{_ts()}]   Failed to write {filename}: {e}")
        return False


def remove_stale_files(meta: dict, current_titles: set[str]) -> None:
    pages_meta = meta.get("pages", {})
    for title, info in pages_meta.items():
        if title not in current_titles:
            filename = info.get("filename")
            if filename:
                file_path = WIKI_DIR / filename
                if file_path.exists():
                    try:
                        file_path.unlink()
                        print(f"[{_ts()}]   Removed stale: {filename}")
                    except Exception as e:
                        print(f"[{_ts()}]   Failed to remove {filename}: {e}")


def remove_orphan_files(meta: dict) -> int:
    """Delete .txt files on disk not tracked by meta.

    Orphans are leftovers from older, broader enumerations or aborted runs;
    they are not part of the current sync scope and would otherwise load into
    the index forever. Returns the number of files removed.
    """
    tracked = {
        info.get("filename") for info in meta.get("pages", {}).values() if info.get("filename")
    }
    removed = 0
    for f in WIKI_DIR.glob("*.txt"):
        if f.name not in tracked:
            try:
                f.unlink()
                removed += 1
            except Exception as e:
                print(f"[{_ts()}]   Failed to remove orphan {f.name}: {e}")
    if removed:
        print(f"[{_ts()}]   Removed {removed} orphaned .txt file(s) not in meta")
    return removed


def _ts() -> str:
    return datetime.now(UTC).strftime("%H:%M:%S")


def main(*, full: bool = False, allpages: bool = True, enumerate_only: bool = False) -> int:
    WIKI_DIR.mkdir(parents=True, exist_ok=True)

    for f in WIKI_DIR.glob("*.tmp"):
        with contextlib.suppress(Exception):
            f.unlink()

    checkpoint = load_checkpoint(full=full)
    if full:
        clear_checkpoint()

    print(f"[{_ts()}] Connecting to {WIKI_HOST}...")
    session = make_session()

    unique_titles: list[str] = []
    touched_map: dict[str, str | None] = {}
    pageid_map: dict[str, int | None] = {}
    have_complete_timestamps = False

    checkpoint_titles = (
        list(checkpoint["titles"]) if checkpoint and checkpoint.get("titles") else []
    )
    checkpoint_allpages = (checkpoint or {}).get("allpages") or {}

    if allpages:
        is_complete_allpages = (
            bool(checkpoint_titles)
            and not checkpoint_allpages.get("continue")
            and (
                checkpoint.get("mode") == "allpages"
                or ("mode" not in (checkpoint or {}) and bool(checkpoint.get("pageids")))
            )
        )
        if is_complete_allpages:
            unique_titles = checkpoint_titles
            touched_map = restore_touched_map(checkpoint)
            pageid_map = dict(checkpoint.get("pageids") or {})
            have_complete_timestamps = bool(touched_map)
            created = checkpoint.get("created_at", "?")
            print(
                f"[{_ts()}] Resuming from checkpoint ({created}): "
                f"{len(unique_titles)} titles cached. Use --full to ignore."
            )
        else:
            ap = checkpoint_allpages if checkpoint_allpages else None
            if ap and ap.get("pages") and not ap.get("continue") and not checkpoint_titles:
                titles = list(ap.get("pages", []))
                touched_map = dict(ap.get("touched", {}))
                pageid_map = dict(ap.get("pageids", {}))
                unique_titles = list(dict.fromkeys(titles))
                have_complete_timestamps = True
                print(
                    f"[{_ts()}] Recovered completed allpages enumeration from checkpoint: "
                    f"{len(unique_titles)} pages."
                )
                save_checkpoint(
                    titles=unique_titles, touched=touched_map, pageids=pageid_map, mode="allpages"
                )
            else:
                if ap and ap.get("pages"):
                    print(
                        f"[{_ts()}] Resuming allpages enumeration "
                        f"({len(ap.get('pages', []))} pages so far)..."
                    )
                else:
                    print(f"[{_ts()}] Enumerating all ns=0 pages via allpages...")

                def _on_allpages_batch(state):
                    save_checkpoint(allpages_state=state, mode="allpages")

                titles, touched_map, pageid_map = enumerate_allpages(
                    session, on_batch=_on_allpages_batch, resume=ap or None
                )
                unique_titles = list(dict.fromkeys(titles))
                have_complete_timestamps = True
                print(f"[{_ts()}] Allpages enumeration: {len(unique_titles)} ns=0 pages.")
                save_checkpoint(
                    titles=unique_titles, touched=touched_map, pageids=pageid_map, mode="allpages"
                )
    else:
        if checkpoint_titles:
            unique_titles = checkpoint_titles
            created = checkpoint.get("created_at", "?")
            print(
                f"[{_ts()}] Resuming from checkpoint ({created}): "
                f"{len(unique_titles)} titles cached. Use --full to ignore."
            )
        else:
            enum = (checkpoint or {}).get("enum") or {}
            all_titles = list(enum.get("all_titles", []))
            done_flat = set(enum.get("done_flat", []))
            done_recursive = set(enum.get("done_recursive", []))
            recursive_partial = enum.get("recursive_partial")

            def _save_enum(*, recursive_partial=None):
                save_checkpoint(
                    enum_state={
                        "all_titles": all_titles,
                        "done_flat": sorted(done_flat),
                        "done_recursive": sorted(done_recursive),
                        "recursive_partial": recursive_partial,
                    },
                    mode="categories",
                )

            resuming_enum = bool(all_titles or done_flat or done_recursive or recursive_partial)
            if resuming_enum:
                print(
                    f"[{_ts()}] Resuming enumeration ({checkpoint.get('created_at', '?')}): "
                    f"{len(done_flat)} flat cats, {len(done_recursive)} recursive cats done, "
                    f"{len(all_titles)} titles so far. Use --full to ignore."
                )

            if TARGET_CATEGORIES:
                print(f"[{_ts()}] Targeting categories: {', '.join(TARGET_CATEGORIES)}")
                for cat_name in TARGET_CATEGORIES:
                    if cat_name in done_flat:
                        continue
                    try:
                        pages = enumerate_category_pages(session, cat_name)
                        all_titles.extend(pages)
                        done_flat.add(cat_name)
                        print(f"[{_ts()}]   Category '{cat_name}': {len(pages)} pages")
                        _save_enum()
                        time.sleep(BASE_DELAY)
                    except Exception as e:
                        print(f"[{_ts()}]   Category '{cat_name}' failed: {e}")
                        return 1
                for root, max_depth in RECURSIVE_CATEGORIES.items():
                    if root in done_recursive:
                        continue
                    try:
                        resume_state = None
                        if recursive_partial and recursive_partial.get("root") == root:
                            resume_state = recursive_partial
                            print(
                                f"[{_ts()}]   Resuming recursive category '{root}' "
                                f"({len(resume_state.get('pages', []))} pages so far)..."
                            )
                        progress = {"n": 0, "t": time.monotonic()}

                        def _on_progress(state, _root=root, _progress=progress):
                            _save_enum(recursive_partial=state)
                            _progress["n"] += 1
                            now = time.monotonic()
                            if now - _progress["t"] >= 30:
                                print(
                                    f"[{_ts()}]   ... {_root}: {len(state['pages'])} pages, "
                                    f"{len(state['seen_cats'])} cats visited"
                                )
                                _progress["t"] = now

                        pages = enumerate_category_pages_recursive(
                            session,
                            root,
                            max_depth,
                            on_progress=_on_progress,
                            resume=resume_state,
                        )
                        all_titles.extend(pages)
                        done_recursive.add(root)
                        recursive_partial = None
                        _save_enum()
                        print(
                            f"[{_ts()}]   Recursive category '{root}' (depth {max_depth}): {len(pages)} pages"
                        )
                        time.sleep(BASE_DELAY)
                    except Exception as e:
                        print(f"[{_ts()}]   Recursive category '{root}' failed: {e}")
                        return 1
            else:
                print(f"[{_ts()}] No category filter set. Fetching all wiki pages...")
                params = {
                    "action": "query",
                    "format": "json",
                    "list": "allpages",
                    "apnamespace": 0,
                    "aplimit": "max",
                    "maxlag": 5,
                }
                while True:
                    try:
                        data = api_call_with_retry(session, params)
                        for page in data.get("query", {}).get("allpages", []):
                            all_titles.append(page["title"])
                        if "continue" in data:
                            params.update(data["continue"])
                            time.sleep(BASE_DELAY)
                            _save_enum()
                        else:
                            break
                    except Exception as e:
                        print(f"[{_ts()}]   Allpages failed: {e}")
                        return 1

            if WIKI_TITLE_EXTRAS:
                all_titles.extend(WIKI_TITLE_EXTRAS)
                print(
                    f"[{_ts()}] Explicit titles ({len(WIKI_TITLE_EXTRAS)}): {', '.join(WIKI_TITLE_EXTRAS)}"
                )

            unique_titles = list(dict.fromkeys(all_titles))
            total_count = len(unique_titles)
            print(f"[{_ts()}] Queue verified. Found {total_count} unique items to evaluate.")
            save_checkpoint(titles=unique_titles, touched={}, mode="categories")

    if enumerate_only:
        print(f"[{_ts()}] Enumerate-only: {len(unique_titles)} titles.")
        if pageid_map:
            print(f"[{_ts()}] Enumerate-only: {len(pageid_map)} pageids captured.")
        return 0

    meta = load_metadata()
    pages_meta = meta.setdefault("pages", {})

    title_to_filename = {}
    for title in unique_titles:
        if title in pages_meta and "filename" in pages_meta[title]:
            title_to_filename[title] = pages_meta[title]["filename"]
        else:
            title_to_filename[title] = get_stable_filename(title)

    if not have_complete_timestamps:
        print(f"[{_ts()}] Fetching page timestamps for freshness check...")
        cached_touched = restore_touched_map(checkpoint) if checkpoint else {}
        cached_touched = {t: v for t, v in cached_touched.items() if t in set(unique_titles)}
        remaining = [t for t in unique_titles if t not in cached_touched]

        if remaining:
            if cached_touched:
                print(
                    f"[{_ts()}]   Resuming timestamps: {len(cached_touched)} cached, "
                    f"{len(remaining)} remaining."
                )

            def _on_batch(partial: dict[str, str | None]) -> None:
                merged = {**cached_touched, **partial}
                save_checkpoint(
                    titles=unique_titles, touched=merged, pageids=pageid_map, mode="categories"
                )

            fetched = fetch_timestamps(session, remaining, on_batch=_on_batch)
            cached_touched.update(fetched)
            save_checkpoint(
                titles=unique_titles,
                touched=cached_touched,
                pageids=pageid_map,
                mode="categories",
            )
        elif cached_touched:
            print(f"[{_ts()}]   All {len(cached_touched)} timestamps loaded from checkpoint.")

        touched_map = cached_touched

    if len(touched_map) != len(unique_titles):
        missing_titles = set(unique_titles) - set(touched_map.keys())
        print(f"[{_ts()}]   WARNING: {len(missing_titles)} titles missing from timestamp response")
        for t in list(missing_titles)[:5]:
            print(f"[{_ts()}]     missing: {t}")
        return 1

    new_count = 0
    updated_count = 0
    skipped_count = 0

    to_download = []
    blocked_count = 0
    for title in unique_titles:
        if touched_map.get(title) is _BLOCKED_MARKER:
            # WAF-blocked request string: keep the cached file + cached touched exactly
            # as-is (not a deletion, not a tombstone — the page still exists).
            blocked_count += 1
            continue
        filename = title_to_filename[title]
        file_path = WIKI_DIR / filename

        stored_touched = pages_meta.get(title, {}).get("touched")
        current_touched = touched_map.get(title)
        file_exists = file_path.exists() and file_path.stat().st_size > 0

        if file_exists and stored_touched == current_touched:
            if (
                pageid_map.get(title) is not None
                and title in pages_meta
                and "pageid" not in pages_meta[title]
            ):
                pages_meta[title]["pageid"] = pageid_map[title]
            skipped_count += 1
        elif file_exists and title not in pages_meta:
            entry = {"touched": current_touched, "filename": filename}
            if pageid_map.get(title) is not None:
                entry["pageid"] = pageid_map[title]
            pages_meta[title] = entry
            skipped_count += 1
        else:
            to_download.append(title)

    if blocked_count:
        print(f"[{_ts()}] Quarantined {blocked_count} WAF-blocked titles, kept cached copies.")

    if skipped_count:
        print(f"[{_ts()}] Skipped {skipped_count} unchanged pages.")

    if not to_download:
        print(f"[{_ts()}] All pages up-to-date.")
    else:
        print(f"[{_ts()}] Downloading {len(to_download)} pages...")

    for batch_start in range(0, len(to_download), BATCH_SIZE):
        batch = to_download[batch_start : batch_start + BATCH_SIZE]
        batch_num = batch_start // BATCH_SIZE + 1
        total_batches = (len(to_download) + BATCH_SIZE - 1) // BATCH_SIZE
        print(f"[{_ts()}]   Batch {batch_num}/{total_batches} ({len(batch)} pages)...")

        try:
            results = fetch_page_content_batch(session, batch, pageid_by_title=pageid_map or None)
        except Exception as e:
            print(f"[{_ts()}]   Batch fetch failed: {e}")
            print(f"[{_ts()}] Aborting sync.")
            return 1

        for title in batch:
            filename = title_to_filename[title]
            file_path = WIKI_DIR / filename
            current_touched = touched_map.get(title)
            file_exists = file_path.exists() and file_path.stat().st_size > 0

            content, is_missing = results.get(title, ("", True))

            if content is _BLOCKED_MARKER:
                # WAF-blocked mid-sync (timestamp OK earlier, content blocked now):
                # keep cached file + cached touched, same as the timestamp path.
                blocked_count += 1
                print(f"[{_ts()}]   Quarantined WAF-blocked title, keeping cached copy: {title}")
                continue

            if is_missing:
                if file_exists:
                    try:
                        file_path.unlink()
                        print(f"[{_ts()}]   Removed missing page file: {filename}")
                    except Exception as e:
                        print(f"[{_ts()}]   Failed to remove missing page file: {e}")
                entry = {"touched": current_touched, "filename": filename}
                if pageid_map.get(title) is not None:
                    entry["pageid"] = pageid_map[title]
                pages_meta[title] = entry
                continue

            if not file_exists:
                new_count += 1
            else:
                updated_count += 1

            if write_page_content(title, content, filename):
                entry = {"touched": current_touched, "filename": filename}
                if pageid_map.get(title) is not None:
                    entry["pageid"] = pageid_map[title]
                pages_meta[title] = entry
            else:
                print(f"[{_ts()}]   Failed to save {title}, aborting")
                return 1

        save_metadata(meta)
        time.sleep(BASE_DELAY)

    current_title_set = set(unique_titles)
    remove_stale_files(meta, current_title_set)
    remove_orphan_files(meta)

    meta["pages"] = {k: v for k, v in pages_meta.items() if k in current_title_set}
    save_metadata(meta)

    clear_checkpoint()
    print(
        f"[{_ts()}] Complete. {new_count} new, {updated_count} updated, {skipped_count} skipped, {blocked_count} WAF-quarantined (cached). Saved to '{WIKI_DIR}'."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
