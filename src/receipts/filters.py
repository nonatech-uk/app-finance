"""Spot documents the pipeline sends as receipts that are not receipts.

Matched on the original filename, which for email-sourced items is the subject
line. These never correspond to a card charge, so they would sit in
pending_match forever. They are kept (status 'not_receipt'), not deleted.
"""

import re

_RULES: list[tuple[re.Pattern, str]] = [
    (re.compile(r"^\s*Sandbox:", re.I), "test email"),
    (re.compile(r"^\s*(Shipped|Dispatched|Delivered|Out for delivery)\s*:", re.I), "shipping notice"),
    (re.compile(r"\bpayment\b.*\b(was unsuccessful|failed|declined)\b", re.I), "failed payment"),
    (re.compile(r"\bupcoming\b.*\bdelivery\b", re.I), "delivery notice"),
    (re.compile(r"\bsubscription\s+cancel+ed\b", re.I), "cancellation notice"),
    (re.compile(r"^\s*Money received from\b", re.I), "incoming payment notice"),
]


def non_receipt_reason(original_filename: str | None) -> str | None:
    """Return why this item is not a receipt, or None if it may be one."""
    if not original_filename:
        return None
    for pattern, reason in _RULES:
        if pattern.search(original_filename):
            return reason
    return None
