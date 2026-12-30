"""Offline tokenizer for the production embedder (bge-small-en-v1.5).

The corpus build must run with no servers up, but chunking has to respect the
embedder's hard 512-token window — a character budget cannot guarantee that,
because token density varies wildly in game text (~2.4 c/t for level tables vs
~4.9 c/t for prose). This loads the exact BERT WordPiece tokenizer the embed
server uses (vendored at ``pgrag/resources/bge_tokenizer.json``) so chunk budgets are
measured in tokens, deterministically and offline.

Reproduction check: this tokenizer returns the same counts llama-server reports
for the same input (``input (N tokens) is larger than the max context size``).
"""

from __future__ import annotations

import importlib.resources as resources
import logging

_logger = logging.getLogger(__name__)

try:
    from tokenizers import Tokenizer

    try:
        from tokenizers import CompiledTokenizer as _RuntimeTokenizer
    except ImportError:  # tokenizers < 1.0
        _RuntimeTokenizer = Tokenizer  # type: ignore[misc,assignment]
except ImportError:  # pragma: no cover - dependency absent
    Tokenizer = None  # type: ignore[assignment]
    _RuntimeTokenizer = None  # type: ignore[assignment]

_tokenizer: _RuntimeTokenizer | False | None = None  # None = not loaded, False = unavailable


def load_tokenizer() -> _RuntimeTokenizer | None:
    """Load the bge-small tokenizer from the vendored asset, or None if unavailable."""
    global _tokenizer
    if _tokenizer is not None:
        return _tokenizer or None
    if Tokenizer is None:
        _tokenizer = False
        return None
    asset = resources.files("pgrag") / "resources" / "bge_tokenizer.json"
    if not asset.is_file():
        _logger.warning("bge tokenizer asset missing at %s; token chunking unavailable", asset)
        _tokenizer = False
        return None
    raw = Tokenizer.from_file(str(asset))
    # tokenizers 1.0 splits config (Tokenizer) from runtime (CompiledTokenizer)
    _tokenizer = raw.compile() if hasattr(raw, "compile") else raw
    return _tokenizer


def token_count(text: str) -> int | None:
    """WordPiece token count for ``text`` (no special tokens), or None if no tokenizer."""
    tok = load_tokenizer()
    if tok is None:
        return None
    return len(tok.encode(text, add_special_tokens=False).ids)


def token_count_many(texts: list[str]) -> list[int | None]:
    """Batch WordPiece token counts; returns None per text if no tokenizer."""
    if not texts:
        return []
    tok = load_tokenizer()
    if tok is None:
        return [None] * len(texts)
    counts: list[int | None] = []
    batch_size = 2048
    for i in range(0, len(texts), batch_size):
        encodings = tok.encode_batch(texts[i : i + batch_size], add_special_tokens=False)
        counts.extend(len(encoding.ids) for encoding in encodings)
    return counts
