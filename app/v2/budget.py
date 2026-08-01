"""Budget accounting for v2 layout extraction.

Budgets are enforced *during* extraction, not only after the whole input has
been processed. Every exclusion is recorded truthfully: page numbers when
known, reasons, and truncation state.
"""

import time
from dataclasses import dataclass, field
from typing import Optional


MAX_PAGES_EXCEEDED = "max_pages_exceeded"
MAX_CHARACTERS_EXCEEDED = "max_characters_exceeded"
TIMEOUT_EXCEEDED = "timeout_exceeded"
MEMBER_UNSUPPORTED = "member_unsupported"
MEMBER_FAILED = "member_failed"


@dataclass
class BudgetTracker:
    """Tracks page, character, and wall-clock budgets during extraction.

    The tracker is intentionally clock-injectable for deterministic tests:
    pass ``now_fn`` returning monotonic seconds.
    """

    max_pages: int
    max_characters: int
    timeout_ms: int
    now_fn: Optional[callable] = None

    _deadline: float = field(default=0.0, init=False)
    _started: bool = field(default=False, init=False)
    _clock: callable = field(init=False)

    included_pages: int = field(default=0, init=False)
    included_characters: int = field(default=0, init=False)
    total_pages_seen: int = field(default=0, init=False)
    unknown_page_count: int = field(default=0, init=False)
    total_members: int = field(default=0, init=False)
    processed_members: int = field(default=0, init=False)
    excluded_members: int = field(default=0, init=False)
    excluded_page_numbers: list[int] = field(default_factory=list, init=False)
    exclusion_reasons: list[str] = field(default_factory=list, init=False)
    input_was_truncated: bool = field(default=False, init=False)

    def __post_init__(self) -> None:
        self._clock = self.now_fn if self.now_fn is not None else time.monotonic

    def start(self) -> None:
        """Begin the wall-clock budget window."""
        if not self._started:
            self._deadline = self._clock() + (self.timeout_ms / 1000.0)
            self._started = True

    def timeout_exceeded(self) -> bool:
        """True when the wall-clock deadline has passed."""
        if not self._started:
            return False
        return self._clock() >= self._deadline

    def pages_remaining(self) -> bool:
        """True while the page budget allows another page."""
        return self.included_pages < self.max_pages

    def can_include_page(self, page_char_count: int) -> bool:
        """True when the page fits inside the character budget."""
        return self.included_characters + page_char_count <= self.max_characters

    def register_page_seen(self) -> None:
        """Count a page whose existence is known (included or excluded)."""
        self.total_pages_seen += 1

    def register_page_excluded(self, page_number: Optional[int] = None, reason: Optional[str] = None) -> None:
        """Record an excluded page with its reason."""
        self.input_was_truncated = True
        if page_number is not None:
            self.excluded_page_numbers.append(page_number)
        if reason and reason not in self.exclusion_reasons:
            self.exclusion_reasons.append(reason)

    def register_page_included(self, page_char_count: int) -> None:
        """Record an included page and its character contribution."""
        self.included_pages += 1
        self.included_characters += page_char_count

    def register_unknown_pages(self) -> None:
        """Record that a skipped member's page count cannot be known safely."""
        self.unknown_page_count += 1

    def register_member(self, *, processed: bool) -> None:
        """Record one enumerated archive member and its processing outcome."""
        self.total_members += 1
        if processed:
            self.processed_members += 1
        else:
            self.excluded_members += 1

    def record_member_excluded(self, reason: str) -> None:
        """Record a member-level exclusion (not page-number specific)."""
        self.input_was_truncated = True
        if reason and reason not in self.exclusion_reasons:
            self.exclusion_reasons.append(reason)
