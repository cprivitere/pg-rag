import json
import os
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from pgrag.config import WIKI_DIR

# Matches downloader filenames: {safe_title}_{8-hex-sha256}.txt
_HASHED_FILE_RE = re.compile(r"^(.*)_[0-9a-f]{8}\.txt$")


def _load_title_map(wiki_dir=None):
    """Map filename -> real wiki page title from the downloader's meta.

    Falls back to {} when meta is missing or unreadable (partial/stale runs).
    """
    wiki_dir = Path(wiki_dir) if wiki_dir else WIKI_DIR
    try:
        meta = json.loads((wiki_dir / ".meta.json").read_text(encoding="utf-8"))
        pages = meta.get("pages", {})
        return {
            info.get("filename"): title for title, info in pages.items() if info.get("filename")
        }
    except (OSError, ValueError, AttributeError):
        return {}


def _read_wiki_file(path):
    return path.read_text(encoding="utf-8"), path.stat().st_mtime


def load_wiki(db, wiki_dir=None):
    wiki_dir = Path(wiki_dir) if wiki_dir else WIKI_DIR
    db.wiki = {}
    db.wiki_mtimes = {}
    title_map = _load_title_map(wiki_dir)
    seen = set()

    entries = []
    for file in sorted(wiki_dir.glob("*.txt")):
        match = _HASHED_FILE_RE.match(file.name)
        if not match:
            continue  # legacy un-hashed files from older downloader schemes

        page_name = title_map.get(file.name, match.group(1))
        if page_name in seen:
            counter = 2
            while f"{page_name}_{counter}" in seen:
                counter += 1
            page_name = f"{page_name}_{counter}"
        seen.add(page_name)
        entries.append((page_name, file))

    files = [file for _, file in entries]
    workers = min(16, os.cpu_count() or 1)
    if len(files) > 32 and workers > 1:
        with ThreadPoolExecutor(max_workers=workers) as executor:
            loaded = list(executor.map(_read_wiki_file, files))
    else:
        loaded = [_read_wiki_file(file) for file in files]

    for (page_name, _file), (text, mtime) in zip(entries, loaded, strict=True):
        db.wiki[page_name] = text
        db.wiki_mtimes[page_name] = mtime

    print(f"Loaded {len(db.wiki)} wiki pages.")
