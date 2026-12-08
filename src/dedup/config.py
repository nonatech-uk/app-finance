"""Deduplication configuration.

Source priorities and cross-source pair definitions.
Rules-as-configuration, not hardcoded logic.
"""

# Lower number = higher priority = preferred in dedup groups
SOURCE_PRIORITY = {
    "monzo_api": 1,
    "wise_api": 1,
    "first_direct_csv": 2,
    "first_direct_pdf": 2,
    "wise_csv": 2,
    "marcus_csv": 2,
    "first_direct_bankivity": 3,
    "ibank": 4,
}


def get_priority(source: str) -> int:
    """Get source priority (lower = better). Unknown sources get 99."""
    return SOURCE_PRIORITY.get(source, 99)


# Source supersession: for these accounts, the superseded source is
# completely discarded — every transaction from it is marked non-preferred.
# Use when the preferred source is authoritative (e.g. bank CSV with
# running balances) and the superseded source is unreliable.
SOURCE_SUPERSEDED = [
    {
        "institution": "first_direct",
        "account_ref": "fd_5682",
        "superseded_source": "ibank",
    },
    {
        "institution": "first_direct",
        "account_ref": "fd_5682",
        "superseded_source": "first_direct_pdf",
    },
    {
        "institution": "first_direct",
        "account_ref": "fd_8897",
        "superseded_source": "ibank",
    },
    {
        "institution": "first_direct",
        "account_ref": "fd_8897",
        "superseded_source": "first_direct_csv",
    },
    {
        # Statement PDFs are continuous to Nov 2026 and reconcile to the
        # penny; Bankivity (feed ended Jun 2026) adds date-shifted dupes.
        "institution": "first_direct",
        "account_ref": "fd_8897",
        "superseded_source": "first_direct_bankivity",
    },
    {
        "institution": "monzo",
        "account_ref": "monzo_current",
        "superseded_source": "ibank",
    },
    {
        "institution": "monzo",
        "account_ref": "monzo_mees_pot",
        "superseded_source": "ibank",
    },
    {
        "institution": "goldman_sachs",
        "account_ref": "marcus",
        "superseded_source": "ibank",
    },
    # Wise — iBank superseded; API kept (daily sync source).
    # Where CSV and API overlap, cross_source_date_amount dedup handles it.
    {
        "institution": "wise",
        "account_ref": "wise_CHF",
        "superseded_source": "ibank",
    },
    {
        "institution": "wise",
        "account_ref": "wise_EUR",
        "superseded_source": "ibank",
    },
    {
        "institution": "wise",
        "account_ref": "wise_GBP",
        "superseded_source": "ibank",
    },
    {
        "institution": "wise",
        "account_ref": "wise_PLN",
        "superseded_source": "ibank",
    },
    {
        "institution": "wise",
        "account_ref": "wise_USD",
        "superseded_source": "ibank",
    },
    # Cash — iBank Cash Withdrawal / STARTING BALANCE entries are selectively
    # suppressed in link_cash_withdrawals.py (not blanket source_superseded,
    # because iBank also has unique spending entries we want to keep).
]


# Sources that can have internal duplicates (same date+amount+merchant
# within the same account). Salt Edge pending/posted = two IDs for one txn.
INTERNAL_DEDUP_SOURCES = ["ibank", "first_direct_bankivity"]


# Manual overrides, verified line-by-line against bank statements where the
# automatic rules get it wrong. Keyed by raw_transaction.id.
#
# MANUAL_SUPPRESS: rows that never hit the account (e.g. card pre-auth holds
# that settled at a different amount, feed duplicates with no marker).
MANUAL_SUPPRESS = {
    # fd_5682 — reconciled against FD statements 20 Feb – 19 Jun 2026 (2026-12-08)
    "0f5a3646-7b8f-4464-956b-318ab913377b": "NHSBSA 11.45 Bankivity dupe of 17 Mar row",
    "2f771069-4252-4a6e-b081-bf4c9033f058": "Enterprise 217.77 pre-auth; settled as 335.07",
    "e3891c33-2713-444b-b504-23f6cc5b2691": "Enterprise 276.03 pre-auth; settled as 495.53",
}

# MANUAL_DISTINCT: genuine repeat purchases (same day/amount/merchant) that
# ibank_internal must NOT merge. Statement shows two separate lines.
MANUAL_DISTINCT = {
    "3839e3b0-19e0-41e0-b875-d73002fcadf4": "Ivy Tower Bridge 91.06 x2, 26 Apr 2026",
    "14c1624e-cdac-46e2-90c5-7a0eeebad77e": "Ivy Tower Bridge 91.06 x2, 26 Apr 2026",
    "f9ec09dd-a1b5-48a0-af44-48c9fecea8a4": "Ringo 4.50 x2, 26 Apr 2026",
    "bc7da939-7319-45e7-b6f9-e1b5d3f3af74": "Ringo 4.50 x2, 26 Apr 2026",
    "015c20f8-d0ba-44bb-b114-5789b11ee31a": "Caffiend 2.90 x2, 21 May 2026",
    "9e1d2825-101d-4cd9-8819-cd8aa540d159": "Caffiend 2.90 x2, 21 May 2026",
}


# Cross-source pairs to check for each institution/account.
CROSS_SOURCE_PAIRS = [
    # Wise — API vs CSV overlap (CSV preferred via SOURCE_PRIORITY)
    # API date is typically 1 day after CSV date
    {
        "institution": "wise",
        "account_ref": "wise_CHF",
        "date_tolerance": 1,
        "pairs": [("wise_csv", "wise_api")],
    },
    {
        "institution": "wise",
        "account_ref": "wise_EUR",
        "date_tolerance": 1,
        "pairs": [("wise_csv", "wise_api")],
    },
    {
        "institution": "wise",
        "account_ref": "wise_GBP",
        "date_tolerance": 1,
        "pairs": [("wise_csv", "wise_api")],
    },
    {
        "institution": "wise",
        "account_ref": "wise_PLN",
        "date_tolerance": 1,
        "pairs": [("wise_csv", "wise_api")],
    },
    {
        "institution": "wise",
        "account_ref": "wise_USD",
        "date_tolerance": 1,
        "pairs": [("wise_csv", "wise_api")],
    },
    # First Direct — Bankivity (Salt Edge) vs existing sources
    # Bankivity dates are typically 1 day before CSV/PDF posting dates
    {
        "institution": "first_direct",
        "account_ref": "fd_5682",
        "date_tolerance": 1,
        "pairs": [
            ("first_direct_bankivity", "first_direct_csv"),
        ],
    },
]
