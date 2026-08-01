"""Safe ZIP archive member processing for v2 layout extraction.

Security controls:
- Reject path traversal and unsafe archive paths.
- Enforce per-member and total size limits.
- Enforce member-count limits.
- No recursive archive extraction.
- No symlink following or writes outside the temporary workspace.

Unsupported members are never fatal to the whole archive: they are marked
``skipped_unsupported`` with warnings, and coverage is reported honestly.
"""

import mimetypes
import posixpath
from io import BytesIO
from typing import Optional
from zipfile import BadZipFile, ZipFile

from .budget import BudgetTracker
from .schemas import Member

MAX_ARCHIVE_MEMBERS = int(__import__("os").getenv("V2_MAX_ARCHIVE_MEMBERS", "200"))
MAX_MEMBER_SIZE = int(__import__("os").getenv("V2_MAX_MEMBER_SIZE_BYTES", str(100 * 1024 * 1024)))
MAX_ARCHIVE_EXPANDED_SIZE = int(
    __import__("os").getenv("V2_MAX_ARCHIVE_EXPANDED_BYTES", str(250 * 1024 * 1024))
)
MAX_COMPRESSION_RATIO = float(__import__("os").getenv("V2_MAX_ZIP_COMPRESSION_RATIO", "100"))

# MIME overrides for formats the stdlib mimetypes map gets wrong or misses.
_MIME_OVERRIDES: dict[str, str] = {
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".doc": "application/msword",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".xls": "application/vnd.ms-excel",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".odt": "application/vnd.oasis.opendocument.text",
    ".rtf": "application/rtf",
    ".csv": "text/csv",
    ".txt": "text/plain",
    ".zip": "application/zip",
}

_NON_DOCUMENT_EXTENSIONS = frozenset({
    # Images
    ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".tiff", ".tif", ".webp", ".svg", ".ico",
    # Metadata / manifest
    ".xml", ".json", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".properties",
    # Archives (no recursive extraction)
    ".rar", ".7z", ".tar", ".gz", ".bz2", ".xz", ".zip",
    # Executables / binaries
    ".exe", ".dll", ".so", ".dylib", ".bin", ".dat",
    # Fonts
    ".ttf", ".otf", ".woff", ".woff2", ".eot",
    # Other non-document
    ".lnk", ".url", ".lock", ".gitkeep", ".ds_store",
    ".msg",
})


def mime_for_name(filename: str) -> Optional[str]:
    """Detect MIME type from a filename (extension-based, deterministic)."""
    idx = filename.rfind(".")
    if idx < 0:
        return None
    ext = filename[idx:].lower()
    if ext in _MIME_OVERRIDES:
        return _MIME_OVERRIDES[ext]
    guessed, _ = mimetypes.guess_type(filename)
    return guessed


def is_unsupported_member(filename: str) -> bool:
    """True when the member is a known non-document type or extensionless."""
    idx = filename.rfind(".")
    if idx < 0:
        return True
    ext = filename[idx:].lower()
    return ext in _NON_DOCUMENT_EXTENSIONS


def _is_safe_member_name(name: str) -> bool:
    """Reject path traversal, absolute paths, drive letters, and backslashes."""
    if not name or name.startswith("/"):
        return False
    if "\\" in name:
        return False
    if len(name) >= 2 and name[1] == ":":
        return False
    normalized = posixpath.normpath(name)
    if normalized.startswith("..") or normalized == "..":
        return False
    if any(part == ".." for part in normalized.split("/")):
        return False
    return True


class ArchiveProcessor:
    """Iterates archive members deterministically (archive entry order)."""

    def __init__(
        self,
        data: bytes,
        archive_file_name: Optional[str],
        budget: BudgetTracker,
        max_members: int = MAX_ARCHIVE_MEMBERS,
        max_member_size: int = MAX_MEMBER_SIZE,
        max_expanded_size: int = MAX_ARCHIVE_EXPANDED_SIZE,
        max_compression_ratio: float = MAX_COMPRESSION_RATIO,
    ):
        self.archive_file_name = archive_file_name
        self.budget = budget
        self.max_members = max_members
        self.max_member_size = max_member_size
        self.max_expanded_size = max_expanded_size
        self.max_compression_ratio = max_compression_ratio

        try:
            self.zip = ZipFile(BytesIO(data))
        except BadZipFile as exc:
            raise ValueError("Invalid or corrupted ZIP archive") from exc

        self._members = [m for m in self.zip.infolist() if not m.is_dir()]

    def close(self) -> None:
        try:
            self.zip.close()
        except Exception:
            pass

    def member_count(self) -> int:
        return len(self._members)

    def is_within_limits(self) -> bool:
        """True when the archive respects member-count and size limits."""
        if self.member_count() > self.max_members:
            return False
        total = 0
        for info in self._members:
            total += info.file_size
            if info.file_size > self.max_member_size:
                return False
            compressed = max(info.compress_size, 1)
            if info.file_size / compressed > self.max_compression_ratio:
                return False
            if total > self.max_expanded_size:
                return False
        return True

    def iter_members(self):
        """Yield ``(name, bytes, status)`` for every member in archive order."""
        for info in self._members:
            if not _is_safe_member_name(info.filename):
                yield info.filename, None, "unsafe_archive_path"
                continue
            if is_unsupported_member(info.filename):
                yield info.filename, None, "unsupported_format"
                continue
            if info.flag_bits & 0x1:
                yield info.filename, None, "encrypted_member"
                continue
            try:
                member_bytes = self.zip.read(info)
            except Exception:
                yield info.filename, None, "corrupt_member"
                continue
            if not member_bytes:
                yield info.filename, None, "corrupt_member"
                continue
            yield info.filename, member_bytes, "extracted"


def unsupported_member_record(
    member_name: str,
    archive_file_name: Optional[str],
    reason: str,
    status: str = "unsupported_format",
) -> Member:
    """Build a Member record for a skipped (unsupported/unsafe) member."""
    return Member(
        archive_file_name=archive_file_name,
        member_file_name=member_name,
        mime_type=None,
        content_sha256=None,
        status=status,
        pages=[],
        block_count=0,
        warnings=[reason],
    )


def failed_member_record(
    member_name: str,
    archive_file_name: Optional[str],
    mime: Optional[str],
    reason: str,
    status: str = "extraction_failed",
    content_sha256: Optional[str] = None,
) -> Member:
    """Build a Member record for a member whose extraction failed."""
    return Member(
        archive_file_name=archive_file_name,
        member_file_name=member_name,
        mime_type=mime,
        content_sha256=content_sha256,
        status=status,
        pages=[],
        block_count=0,
        warnings=[reason],
    )


def budget_skipped_member_record(
    member_name: str, archive_file_name: Optional[str], reason: str
) -> Member:
    """Build a Member record for a member skipped because budgets ran out."""
    return Member(
        archive_file_name=archive_file_name,
        member_file_name=member_name,
        mime_type=mime_for_name(member_name),
        content_sha256=None,
        status="skipped_budget",
        pages=[],
        block_count=0,
        warnings=[reason],
    )
