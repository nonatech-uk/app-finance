#!/usr/bin/env python3
"""Re-run receipt matching over the pending_match backlog.

Marks obvious non-receipts as 'not_receipt', then re-attempts auto-matching
for the rest. Dry run by default: everything runs inside one transaction
that is rolled back. Pass --apply to commit.

    python scripts/receipt_rematch.py            # dry run, prints report
    python scripts/receipt_rematch.py --apply
"""

import argparse
import collections
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import psycopg2

from config.settings import settings
from src.receipts.filters import non_receipt_reason
from src.receipts.matcher import auto_match_receipt


class _NoCommit:
    """Connection wrapper that turns commit() into a no-op (for dry runs)."""

    def __init__(self, conn):
        self._conn = conn

    def cursor(self):
        return self._conn.cursor()

    def commit(self):
        pass


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="commit changes")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING,
                        format="%(message)s")

    raw = psycopg2.connect(settings.dsn)
    conn = raw if args.apply else _NoCommit(raw)
    cur = raw.cursor()

    cur.execute("""
        SELECT id, original_filename, extracted_date, extracted_amount,
               extracted_currency, extracted_merchant
        FROM receipt
        WHERE match_status = 'pending_match'
        ORDER BY extracted_date NULLS LAST, uploaded_at
    """)
    pending = cur.fetchall()
    outcome = collections.Counter()
    lines = collections.defaultdict(list)

    for rid, fname, d, amt, ccy, merchant in pending:
        label = f"{d or '----------'}  {amt!s:>10} {(ccy or '').strip():3}  {(merchant or '')[:38]:38}  {(fname or '')[:50]}"
        reason = non_receipt_reason(fname)
        if reason:
            cur.execute("""
                UPDATE receipt
                SET match_status = 'not_receipt',
                    notes = CONCAT_WS(E'\\n', NULLIF(notes, ''), %s),
                    updated_at = now()
                WHERE id = %s
            """, (f"Not a receipt: {reason}", str(rid)))
            conn.commit()
            key = f"not_receipt ({reason})"
            outcome[key] += 1
            lines[key].append(label)
            continue

        cur.execute("SELECT match_status FROM receipt WHERE id = %s", (str(rid),))
        if cur.fetchone()[0] != "pending_match":
            # Already linked as the twin of a receipt matched earlier in this run
            outcome["matched: twin"] += 1
            lines["matched: twin"].append(label + "  (linked when its pair matched)")
            continue

        result = auto_match_receipt(conn, rid)
        if result and result.get("matched"):
            key = f"matched: {result.get('via', '?')}"
            cur.execute("""SELECT at.posted_at, at.amount, at.currency, at.raw_merchant
                           FROM active_transaction at WHERE at.id = %s""",
                        (result["transaction_id"],))
            t = cur.fetchone()
            label += f"\n      -> {t[0]}  {t[1]} {t[2].strip()}  {t[3][:45]}  conf={result['confidence']}" if t else ""
        else:
            key = "still pending"
        outcome[key] += 1
        lines[key].append(label)

    if args.apply:
        raw.commit()
    else:
        raw.rollback()

    print(f"{'APPLIED' if args.apply else 'DRY RUN (rolled back)'}: {len(pending)} pending receipts\n")
    for key, n in sorted(outcome.items(), key=lambda kv: (kv[0] == "still pending", kv[0])):
        print(f"{n:4}  {key}")
    for key in sorted(lines, key=lambda k: (k == "still pending", k)):
        if key == "still pending":
            continue
        print(f"\n== {key} ==")
        for line in lines[key]:
            print("  " + line)
    raw.close()


if __name__ == "__main__":
    main()
