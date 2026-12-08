#!/usr/bin/env python3
"""Push business transactions to Xero.

Queries unsynced business-scope transactions from the finance system,
maps categories to Xero account codes, and creates BankTransactions
via the Xero API.

Usage:
    python scripts/xero_sync.py                  # interactive auth
    python scripts/xero_sync.py --headless        # token refresh only (for daily sync)
    python scripts/xero_sync.py --dry-run         # show what would be pushed
    python scripts/xero_sync.py --since 2025-06-01
"""

import argparse
import sys
from datetime import date, datetime, timezone
import re
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import psycopg2

from config.settings import settings
from src.ingestion.xero import (
    authenticate, build_bank_transaction, create_bank_transactions,
    create_invoice_payment, get_bank_transactions, get_open_sales_invoices,
    get_payments, get_tracking_options,
    update_bank_transaction, AuthRequiredError,
)

BATCH_SIZE = 50


def fetch_unsynced_transactions(conn, since: date | None = None) -> list[dict]:
    """Fetch business transactions not yet synced to Xero."""
    cur = conn.cursor()

    since_clause = ""
    params: dict = {}
    if since:
        since_clause = "AND rt.posted_at >= %(since)s"
        params["since"] = since

    cur.execute(f"""
        SELECT
            rt.id,
            rt.posted_at,
            rt.amount,
            rt.currency,
            rt.raw_merchant,
            rt.raw_memo,
            ct.cleaned_merchant,
            COALESCE(cm_override.display_name, cm_override.name,
                     cm.display_name, cm.name) AS merchant_name,
            COALESCE(tcat.full_path, cat_override.full_path, cat.full_path) AS category_path,
            (SELECT array_agg(tt.tag ORDER BY tt.tag) FROM transaction_tag tt
              WHERE tt.raw_transaction_id = rt.id AND tt.tag ILIKE 'client:%%') AS client_tags
        FROM active_transaction rt
        JOIN account a
            ON a.institution = rt.institution AND a.account_ref = rt.account_ref
        LEFT JOIN cleaned_transaction ct ON ct.raw_transaction_id = rt.id
        LEFT JOIN merchant_raw_mapping mrm ON mrm.cleaned_merchant = ct.cleaned_merchant
        LEFT JOIN canonical_merchant cm ON cm.id = mrm.canonical_merchant_id
        LEFT JOIN transaction_merchant_override tmo ON tmo.raw_transaction_id = rt.id
        LEFT JOIN canonical_merchant cm_override ON cm_override.id = tmo.canonical_merchant_id
        LEFT JOIN category cat ON cat.full_path = cm.category_hint
        LEFT JOIN category cat_override ON cat_override.full_path = cm_override.category_hint
        LEFT JOIN transaction_category_override tco ON tco.raw_transaction_id = rt.id
        LEFT JOIN category tcat ON tcat.full_path = tco.category_path
        LEFT JOIN xero_sync_log xsl ON xsl.raw_transaction_id = rt.id
        WHERE a.scope = 'business'
          AND a.is_archived IS NOT TRUE
          AND xsl.id IS NULL
          -- Monzo pot moves are internal to the account, not bank activity
          AND (rt.raw_data->'metadata'->>'pot_id') IS NULL
          AND COALESCE(rt.raw_data->>'scheme', '') NOT LIKE '%%\\_pot'
          {since_clause}
        ORDER BY rt.posted_at, rt.id
    """, params)

    columns = [desc[0] for desc in cur.description]
    return [dict(zip(columns, row)) for row in cur.fetchall()]


def load_account_mappings(conn) -> dict[str, str]:
    """Load category_path -> xero_account_code mappings."""
    cur = conn.cursor()
    cur.execute("SELECT category_path, xero_account_code FROM xero_account_mapping")
    return {row[0]: row[1] for row in cur.fetchall()}


def resolve_account_code(category_path: str | None, mappings: dict[str, str],
                         txn_type: str = "SPEND") -> str:
    """Find the best matching Xero account code for a category path.

    Tries exact match first, then walks up the hierarchy.
    Falls back to the configured default code for spend or receive.
    """
    if category_path and category_path in mappings:
        return mappings[category_path]

    # Walk up the hierarchy: "Expenses:Office:Supplies" -> "Expenses:Office" -> "Expenses"
    if category_path:
        parts = category_path.split(":")
        for i in range(len(parts) - 1, 0, -1):
            parent = ":".join(parts[:i])
            if parent in mappings:
                return mappings[parent]

    if txn_type == "RECEIVE":
        return settings.xero_default_receive_code
    return settings.xero_default_account_code


def record_sync(conn, raw_transaction_id: str, xero_transaction_id: str):
    """Record a successful sync in xero_sync_log."""
    cur = conn.cursor()
    cur.execute("""
        INSERT INTO xero_sync_log (raw_transaction_id, xero_transaction_id)
        VALUES (%s, %s)
        ON CONFLICT (raw_transaction_id) DO NOTHING
    """, (str(raw_transaction_id), xero_transaction_id))


CLIENT_TAG_PREFIX = "client:"


def slugify(name: str) -> str:
    """'Ewhurst Parish Council' -> 'ewhurst-parish-council'."""
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


def load_client_options(access_token: str) -> tuple[str, dict[str, str]]:
    """(tracking category name, {slug: option name}) for the client tracking category."""
    name, options = get_tracking_options(access_token, settings.xero_client_tracking_category)
    return name, {slugify(o): o for o in options}


def resolve_client(client_tags: list[str] | None, options: dict[str, str]) -> tuple[str | None, str | None]:
    """Map a txn's client:<slug> tags to a tracking option.

    Returns (option_name, problem). problem is set when the txn should be held
    back: more than one client tag, or a slug with no matching Xero option.
    """
    slugs = sorted({slugify(t[len(CLIENT_TAG_PREFIX):]) for t in (client_tags or [])})
    if not slugs:
        return None, None
    if len(slugs) > 1:
        return None, f"several client tags ({', '.join(slugs)})"
    if slugs[0] not in options:
        return None, f"no Xero option for client:{slugs[0]}"
    return options[slugs[0]], None


def _parse_xero_date(d: str) -> date:
    """Xero dates come as /Date(epoch-ms+0000)/."""
    m = re.search(r'/Date\((\d+)', d or "")
    if m:
        return datetime.fromtimestamp(int(m.group(1)) / 1000, tz=timezone.utc).date()
    return date.fromisoformat((d or "")[:10])


def find_existing_entries(access_token: str, bank_account_id: str) -> list[dict]:
    """Everything already in Xero for this bank account, as {id, date, type, amount}."""
    entries = []
    for bt in get_bank_transactions(access_token, bank_account_id):
        entries.append({
            "id": bt["BankTransactionID"],
            "date": _parse_xero_date(bt.get("Date", "")),
            "type": "RECEIVE" if bt.get("Type", "").startswith("RECEIVE") else "SPEND",
            "amount": round(abs(float(bt.get("Total", 0))), 2),
        })
    for p in get_payments(access_token, bank_account_id):
        receive = p.get("PaymentType", "").startswith("ACCREC")
        entries.append({
            "id": p["PaymentID"],
            "date": _parse_xero_date(p.get("Date", "")),
            "type": "RECEIVE" if receive else "SPEND",
            "amount": round(abs(float(p.get("Amount", 0))), 2),
        })
    return entries


def match_existing(existing: list[dict], used: set[str], posted: date,
                   txn_type: str, amount: float, window: int) -> str | None:
    """Nearest-dated unused Xero entry with the same type and amount within +/- window days."""
    amount = round(amount, 2)
    best, best_gap = None, None
    for e in existing:
        if e["id"] in used or e["type"] != txn_type or e["amount"] != amount:
            continue
        gap = abs((e["date"] - posted).days)
        if gap <= window and (best_gap is None or gap < best_gap):
            best, best_gap = e["id"], gap
    return best


def match_open_invoice(invoices: list[dict], used: set[str], posted: date,
                       amount: float, window: int) -> dict | None:
    """Oldest open sales invoice whose amount due equals this receipt and that was
    raised no later than `window` days after it."""
    amount = round(amount, 2)
    candidates = [
        inv for inv in invoices
        if inv["InvoiceID"] not in used
        and round(float(inv.get("AmountDue", 0)), 2) == amount
        and (_parse_xero_date(inv.get("Date", "")) - posted).days <= window
    ]
    candidates.sort(key=lambda inv: _parse_xero_date(inv.get("Date", "")))
    return candidates[0] if candidates else None


def sync_to_xero(headless: bool = False, since: date | None = None, dry_run: bool = False) -> dict:
    """Main sync entry point: push new transactions, then bring client tracking up to date.

    Returns {"pushed": n, "skipped": n, "failed": n, "held": n, "tracked": n, "errors": [...]}.
    """
    access_token = authenticate(headless=headless)

    bank_account_id = settings.xero_bank_account_id
    if not bank_account_id:
        raise RuntimeError(
            "XERO_BANK_ACCOUNT_ID not configured. Run: python scripts/xero_setup.py"
        )

    # Never look before the configured start date (older txns were reconciled by hand)
    start = date.fromisoformat(settings.xero_sync_start_date) if settings.xero_sync_start_date else None
    if start and (since is None or since < start):
        since = start

    client_category, client_options = load_client_options(access_token)
    if not client_category:
        print(f"  No '{settings.xero_client_tracking_category}' tracking category in Xero; "
              "client tags will hold transactions back.")

    conn = psycopg2.connect(settings.dsn)
    try:
        result = _push_unsynced(conn, access_token, bank_account_id, since, dry_run,
                                client_category, client_options)
        result.setdefault("held", 0)
        result.setdefault("invoice_payments", 0)
        result["tracked"] = 0
        if client_category:
            tracked, errs = apply_client_tracking(conn, access_token, bank_account_id,
                                                  client_category, client_options, dry_run)
            result["tracked"] = tracked
            result["errors"] = result.get("errors", []) + errs
        return result
    finally:
        conn.close()


def apply_client_tracking(conn, access_token: str, bank_account_id: str,
                          client_category: str, client_options: dict[str, str],
                          dry_run: bool = False) -> tuple[int, list[str]]:
    """Set the client tracking option on already-pushed Xero entries whose tag says so.

    Covers transactions tagged after they were pushed, and tag changes. Only
    entries we created (or matched to a Xero bank transaction) are touched;
    entries with no client tag are left alone, so tracking set by hand in Xero stays.
    """
    cur = conn.cursor()
    cur.execute("""
        SELECT xsl.xero_transaction_id,
               array_agg(tt.tag ORDER BY tt.tag) AS client_tags
        FROM xero_sync_log xsl
        JOIN transaction_tag tt ON tt.raw_transaction_id = xsl.raw_transaction_id
        WHERE tt.tag ILIKE 'client:%%'
          AND xsl.xero_transaction_id NOT LIKE 'skipped-%%'
        GROUP BY xsl.xero_transaction_id
    """)
    wanted: dict[str, str] = {}
    errors: list[str] = []
    for xero_ref, tags in cur.fetchall():
        xero_id = xero_ref.removeprefix("matched-existing-")
        if len({t.lower() for t in tags}) > 1:
            # Cost split across clients: the Xero entry is split into per-client
            # lines by hand, so leave its tracking alone
            continue
        option, problem = resolve_client(tags, client_options)
        if problem:
            errors.append(f"tracking for {xero_id}: {problem}")
        elif option:
            wanted[xero_id] = option
    if not wanted:
        return 0, errors

    updated = 0
    manual: list[str] = []
    for bt in get_bank_transactions(access_token, bank_account_id):
        option = wanted.get(bt["BankTransactionID"])
        if not option:
            continue
        lines = bt.get("LineItems", [])
        current = {tr.get("Option") for li in lines for tr in li.get("Tracking", [])
                   if tr.get("Name") == client_category}
        if lines and current == {option}:
            continue
        if bt.get("IsReconciled"):
            # Xero's API refuses edits to reconciled bank transactions; the UI allows it
            manual.append(f"{_parse_xero_date(bt.get('Date', ''))} "
                          f"{(bt.get('Contact') or {}).get('Name', '?')} {bt.get('Total')} -> {option}")
            continue
        if dry_run:
            print(f"    [DRY RUN] would set {client_category}={option} on {bt['BankTransactionID']}")
            updated += 1
            continue
        new_lines = []
        for li in lines:
            keep = [tr for tr in li.get("Tracking", []) if tr.get("Name") != client_category]
            new_lines.append({
                "LineItemID": li["LineItemID"],
                "Description": li.get("Description", ""),
                "AccountCode": li.get("AccountCode"),
                "TaxType": li.get("TaxType", "NONE"),
                "Quantity": li.get("Quantity", 1),
                "UnitAmount": li.get("UnitAmount", li.get("LineAmount")),
                "LineAmount": li.get("LineAmount"),
                "Tracking": [{"Name": tr["Name"], "Option": tr["Option"]} for tr in keep]
                            + [{"Name": client_category, "Option": option}],
            })
        resp = update_bank_transaction(access_token, {
            "BankTransactionID": bt["BankTransactionID"],
            "LineItems": new_lines,
        })
        body = resp.json() if resp.content else {}
        el = (body.get("BankTransactions") or body.get("Elements") or [{}])[0]
        if resp.ok and not el.get("ValidationErrors"):
            updated += 1
        else:
            msg = "; ".join(e.get("Message", "") for e in el.get("ValidationErrors", [])) \
                or body.get("Message") or resp.text[:200]
            errors.append(f"tracking for {bt['BankTransactionID']}: {msg}")
    if manual:
        print(f"  Client tracking: {len(manual)} reconciled Xero entr{'y' if len(manual) == 1 else 'ies'} "
              "need the Client set by hand in Xero (API can't edit reconciled entries):")
        for m in manual:
            print(f"    {m}")
    if updated:
        print(f"  Client tracking: {updated} Xero entr{'y' if updated == 1 else 'ies'} "
              f"{'would be ' if dry_run else ''}updated.")
    return updated, errors


def _push_unsynced(conn, access_token: str, bank_account_id: str, since: date | None,
                   dry_run: bool, client_category: str, client_options: dict[str, str]) -> dict:
    """Push business transactions not yet in xero_sync_log."""
    txns = fetch_unsynced_transactions(conn, since=since)
    if not txns:
        print("  No unsynced business transactions found.")
        return {"pushed": 0, "skipped": 0, "failed": 0, "errors": []}

    print(f"  Found {len(txns)} unsynced transactions" + (f" since {since}." if since else "."))
    mappings = load_account_mappings(conn)

    # Filter out zero-amount transactions (pre-auths, holds)
    skipped_zero = [t for t in txns if float(t["amount"]) == 0]
    txns = [t for t in txns if float(t["amount"]) != 0]
    if skipped_zero:
        print(f"  Skipped {len(skipped_zero)} zero-amount transactions (pre-auths).")
        if not dry_run:
            # Mark them as synced so they don't come back
            for t in skipped_zero:
                record_sync(conn, t["id"], "skipped-zero-amount")
            conn.commit()

    if not txns:
        print("  No non-zero transactions to push.")
        return {"pushed": 0, "skipped": len(skipped_zero), "failed": 0, "errors": []}

    # Dedup against what Xero already holds for this bank account:
    # spend/receive money (bank feed reconciliations, earlier pushes) and
    # invoice/bill payments. Bank-feed dates are settlement dates, so match
    # on type + amount within a window of days, nearest date first.
    print("  Fetching existing Xero entries for dedup...")
    existing = find_existing_entries(access_token, bank_account_id)
    print(f"  Found {len(existing)} existing entries in Xero.")
    window = settings.xero_dedup_window_days
    used: set[str] = set()

    # Money arriving for an approved sales invoice (anticipated income) is
    # recorded as a payment against that invoice, not as new income
    open_invoices = get_open_sales_invoices(access_token)
    if open_invoices:
        print(f"  Found {len(open_invoices)} open sales invoices awaiting payment.")
    used_invoices: set[str] = set()
    paid_invoices = 0
    errors: list[str] = []

    xero_txns = []
    txn_map = {}  # index in xero_txns -> our transaction row
    matched = 0
    held = 0

    for txn in txns:
        merchant = txn["merchant_name"] or txn["cleaned_merchant"] or txn["raw_merchant"] or "Unknown"
        amount = float(txn["amount"])
        txn_type = "SPEND" if amount < 0 else "RECEIVE"
        account_code = resolve_account_code(txn["category_path"], mappings, txn_type)
        description = txn["raw_memo"] or ""

        xero_id = match_existing(existing, used, txn["posted_at"], txn_type, abs(amount), window)
        if xero_id:
            used.add(xero_id)
            if not dry_run:
                record_sync(conn, txn["id"], f"matched-existing-{xero_id}")
            matched += 1
            continue

        if txn_type == "RECEIVE":
            inv = match_open_invoice(open_invoices, used_invoices, txn["posted_at"], amount, window)
            if inv:
                used_invoices.add(inv["InvoiceID"])
                label = (f"{inv.get('InvoiceNumber', '?')} "
                         f"{(inv.get('Contact') or {}).get('Name', '?')}")
                if dry_run:
                    print(f"    [DRY RUN] {txn['posted_at']} {amount:.2f} would pay invoice {label}")
                    paid_invoices += 1
                    continue
                pay = create_invoice_payment(access_token, inv["InvoiceID"], bank_account_id,
                                             txn["posted_at"].isoformat(), amount, merchant)
                if pay.get("PaymentID") and not pay.get("ValidationErrors"):
                    record_sync(conn, txn["id"], f"invoice-payment-{pay['PaymentID']}")
                    conn.commit()
                    print(f"  {txn['posted_at']} {amount:.2f} recorded as payment of invoice {label}")
                    paid_invoices += 1
                else:
                    msg = "; ".join(e.get("Message", "") for e in pay.get("ValidationErrors", []))
                    errors.append(f"{txn['posted_at']} {merchant}: payment of {label} failed: {msg or pay}")
                continue

        client_option, problem = resolve_client(txn["client_tags"], client_options)
        if problem:
            # Leave unsynced so it goes once the tag or the Xero option is fixed
            print(f"  Holding back {txn['posted_at']} {merchant} {amount:.2f}: {problem}")
            held += 1
            continue
        tracking = ([{"Name": client_category, "Option": client_option}]
                    if client_option else None)

        i = len(xero_txns)
        xero_txn = build_bank_transaction(
            txn_type=txn_type,
            merchant=merchant,
            bank_account_id=bank_account_id,
            date=txn["posted_at"].isoformat(),
            amount=abs(amount),
            account_code=account_code,
            reference=str(txn["id"]),
            description=description,
            tracking=tracking,
        )
        xero_txns.append(xero_txn)
        txn_map[i] = txn

    if matched:
        if not dry_run:
            conn.commit()
        print(f"  Dedup: {matched} transactions matched existing Xero entries (skipped).")

    if not xero_txns:
        print("  All transactions matched existing Xero entries. Nothing to push.")
        return {"pushed": 0, "skipped": matched + len(skipped_zero), "failed": len(errors),
                "held": held, "invoice_payments": paid_invoices, "errors": errors}

    if dry_run:
        print(f"\n  [DRY RUN] Would push {len(xero_txns)} transactions:")
        for i, xt in enumerate(xero_txns):
            li = xt['LineItems'][0]
            client = "".join(f"  [{tr['Option']}]" for tr in li.get("Tracking", []))
            print(f"    {xt['Date']}  {xt['Type']:7s}  {li['LineAmount']:>10.2f}  "
                  f"{xt['Contact']['Name'][:30]:<30s}  → {li['AccountCode']}{client}")
        return {"pushed": 0, "skipped": len(xero_txns) + matched, "failed": 0,
                "held": held, "invoice_payments": paid_invoices, "errors": errors}

    # Push in batches
    pushed = 0
    failed = len(errors)

    for batch_start in range(0, len(xero_txns), BATCH_SIZE):
        batch = xero_txns[batch_start:batch_start + BATCH_SIZE]
        batch_indices = list(range(batch_start, batch_start + len(batch)))

        try:
            result = create_bank_transactions(access_token, batch)
            # Xero returns "BankTransactions" on success, "Elements" on 400
            created = result.get("BankTransactions") or result.get("Elements") or []

            for j, created_txn in enumerate(created):
                idx = batch_indices[j]
                if created_txn.get("HasValidationErrors") or created_txn.get("ValidationErrors"):
                    errs = created_txn.get("ValidationErrors", [])
                    msg = "; ".join(e.get("Message", "") for e in errs)
                    row = txn_map[idx]
                    merchant = row.get('merchant_name') or row.get('raw_merchant') or '?'
                    errors.append(f"{row['posted_at']} {merchant}: {msg}")
                    failed += 1
                else:
                    xero_id = created_txn.get("BankTransactionID", "unknown")
                    record_sync(conn, txn_map[idx]["id"], xero_id)
                    pushed += 1

            conn.commit()
            print(f"  Batch {batch_start // BATCH_SIZE + 1}: "
                  f"{sum(1 for c in created if not c.get('HasValidationErrors'))}/{len(batch)} OK")

        except Exception as e:
            errors.append(f"  Batch {batch_start // BATCH_SIZE + 1} failed: {e}")
            failed += len(batch)

    if errors:
        print("\n  Errors:")
        for err in errors:
            print(f"    {err}")

    return {"pushed": pushed, "skipped": 0, "failed": failed, "held": held,
            "invoice_payments": paid_invoices, "errors": errors}


def main():
    parser = argparse.ArgumentParser(description="Sync business transactions to Xero")
    parser.add_argument("--headless", action="store_true", help="Token refresh only (no browser)")
    parser.add_argument("--dry-run", action="store_true", help="Show what would be pushed")
    parser.add_argument("--since", type=str, help="Only sync transactions from this date (YYYY-MM-DD)")
    args = parser.parse_args()

    since = date.fromisoformat(args.since) if args.since else None

    print("=== Xero Sync ===\n")
    try:
        result = sync_to_xero(headless=args.headless, since=since, dry_run=args.dry_run)
        print(f"\nResult: pushed={result['pushed']}, failed={result['failed']}, "
              f"held={result.get('held', 0)}, invoice payments={result.get('invoice_payments', 0)}, "
              f"tracking updated={result.get('tracked', 0)}")
        for err in result.get("errors", []):
            print(f"  {err}")
    except AuthRequiredError as e:
        print(f"\nAuth required: {e}")
        sys.exit(1)
    except Exception as e:
        print(f"\nError: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
