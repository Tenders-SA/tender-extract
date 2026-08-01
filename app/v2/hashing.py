"""Stable SHA-256 hashing for v2 layout extraction.

Document identity is computed over the original submitted bytes. Page/layout
hashes remain deterministic text hashes and are intentionally separate.
"""

import hashlib

from .schemas import TEXT_SEPARATOR


def sha256_text(text: str) -> str:
    """Stable SHA-256 hex digest of UTF-8 encoded text."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_bytes(data: bytes) -> str:
    """SHA-256 hex digest of the original document or archive-member bytes."""
    return hashlib.sha256(data).hexdigest()


def sha256_pages(page_texts: list[str]) -> str:
    """Stable SHA-256 of page texts concatenated in document order.

    Uses the same separator for every concatenation so identical content
    always produces the identical digest.
    """
    return sha256_text(TEXT_SEPARATOR.join(page_texts))
