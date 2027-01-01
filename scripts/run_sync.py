"""Unified cloud sync runner for GitHub Actions (private repo) or headless cron.

1. Reads Cards, Category_Rules, Merchant_Overrides, and Form Responses 1 via a
   Google Cloud Service Account (GOOGLE_SERVICE_ACCOUNT_JSON).
2. Processes any unprocessed rule requests in Form Responses 1 (regex first,
   optional Gemini REST fallback if GEMINI_API_KEY is set), updates
   Merchant_Overrides, and marks those form rows as Processed.
3. Fetches recent SimpleFIN transactions (SIMPLEFIN_ACCESS_URL), audits them
   against the updated rules (including Missed Cash Back), and writes fresh
   rows to Audit_Findings.
"""

from __future__ import annotations

import argparse
import os
import pathlib
import sys
import time
from typing import Any

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

import audit_transactions as audit  # noqa: E402
import process_rule_inbox as inbox  # noqa: E402
import sheets_client as sc  # noqa: E402


def load_live_db_from_sheets(
    client: Any, spreadsheet_id: str
) -> tuple[dict[str, list[dict[str, str]]], list[list[str]]]:
    cards_rows = client.read_range(spreadsheet_id, "Cards!A1:Z200")
    rules_rows = client.read_range(spreadsheet_id, "Category_Rules!A1:Z200")
    overrides_rows = client.read_range(spreadsheet_id, "Merchant_Overrides!A1:Z500")
    form_rows = client.read_range(spreadsheet_id, f"'{inbox.DEFAULT_INBOX_SHEET}'!A1:D500")

    db = {
        "cards": [c for c in sc.matrix_to_dicts(cards_rows) if c.get("Card Name")],
        "categoryRules": [r for r in sc.matrix_to_dicts(rules_rows) if r.get("Category")],
        "merchantOverrides": [m for m in sc.matrix_to_dicts(overrides_rows) if m.get("Merchant Name")],
    }
    return db, form_rows


def run_sync(
    client: Any,
    spreadsheet_id: str,
    simplefin_access_url: str,
    *,
    days: int = 14,
    gemini_api_key: str = "",
    dry_run: bool = False,
    simplefin_payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    _, clues, _ = audit.load_index_metadata()
    db, form_rows = load_live_db_from_sheets(client, spreadsheet_id)
    if not db["cards"]:
        raise RuntimeError("Cards tab is empty; aborting sync.")

    # Step 1: Process any unprocessed Form Responses 1 rule requests & Fix Me feedback
    pending = inbox.extract_pending_rows_from_matrix(form_rows)
    new_overrides: list[dict[str, str]] = []
    processed_rows: list[int] = []
    review_rows: list[int] = []
    skipped_rows: list[tuple[int, str]] = []

    for row_num, req_text, details_text in pending:
        is_fix_me = inbox.is_fix_me_request(req_text, details_text)
        parsed = inbox.parse_rule_text(req_text, db, clues, details_json=details_text)
        if not parsed and not is_fix_me and gemini_api_key:
            parsed = inbox.classify_rule_with_gemini(req_text, db, gemini_api_key)
        if parsed:
            new_overrides.append(parsed)
            processed_rows.append(row_num)
        elif is_fix_me:
            # Logic/bug feedback stays queued as Needs Code Review rather than creating a bogus override
            review_rows.append(row_num)
        else:
            skipped_rows.append((row_num, req_text))

    if new_overrides or review_rows:
        override_ops = inbox.build_override_batch(
            new_overrides,
            db["merchantOverrides"],
            processed_sheet_rows=processed_rows,
            review_sheet_rows=review_rows,
            inbox_sheet=inbox.DEFAULT_INBOX_SHEET,
        )
        if not dry_run:
            client.apply_batch(spreadsheet_id, override_ops)
        # Update in-memory DB so the immediately following transaction audit uses new overrides
        by_name = {m["Merchant Name"].lower().strip(): m for m in db["merchantOverrides"]}
        for row in new_overrides:
            by_name[row["Merchant Name"].lower().strip()] = row
        db["merchantOverrides"] = list(by_name.values())

    # Step 2: Preserve previously Dismissed audit items across re-syncs
    dismissed_keys: set[tuple[str, str, str, str]] = set()
    try:
        existing_audit_rows = client.read_range(spreadsheet_id, "Audit_Findings!A1:L500")
        for existing in sc.matrix_to_dicts(existing_audit_rows):
            if (existing.get("Status") or "").strip().lower() == "dismissed":
                dismissed_keys.add(
                    (
                        (existing.get("Date") or "").strip().lower(),
                        (existing.get("Amount") or "").strip().lower(),
                        (existing.get("Merchant") or "").strip().lower(),
                        (existing.get("Card Used") or "").strip().lower(),
                    )
                )
    except Exception:
        dismissed_keys = set()

    # Step 3: Fetch SimpleFIN transactions and audit against updated rules
    payload = (
        simplefin_payload
        if simplefin_payload is not None
        else audit.fetch_simplefin_accounts(simplefin_access_url, days=days)
    )
    findings = audit.audit_accounts(payload, db, clues)
    if dismissed_keys:
        for f in findings:
            fkey = (
                (f.get("Date") or "").strip().lower(),
                (f.get("Amount") or "").strip().lower(),
                (f.get("Merchant") or "").strip().lower(),
                (f.get("Card Used") or "").strip().lower(),
            )
            if fkey in dismissed_keys:
                f["Status"] = "Dismissed"
                f["Missed Cash Back"] = "$0.00"
    audit_ops = audit.build_gsheets_batch(findings)
    if not dry_run:
        client.apply_batch(spreadsheet_id, audit_ops)

    status_counts: dict[str, int] = {}
    for f in findings:
        status_counts[f["Status"]] = status_counts.get(f["Status"], 0) + 1

    return {
        "rules_processed": len(new_overrides),
        "rules_for_review": len(review_rows),
        "rules_skipped": len(skipped_rows),
        "transactions_audited": len(findings),
        "status_counts": status_counts,
        "dry_run": dry_run,
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Run full Which Card? rule-inbox sync + SimpleFIN transaction audit."
    )
    parser.add_argument(
        "--spreadsheet-id",
        default=os.environ.get("SPREADSHEET_ID", audit.DEFAULT_SPREADSHEET_ID),
    )
    parser.add_argument(
        "--days",
        type=int,
        default=int(os.environ.get("AUDIT_DAYS", "14")),
    )
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    simplefin_url = os.environ.get("SIMPLEFIN_ACCESS_URL", "").strip()
    if not simplefin_url and audit.DEFAULT_SECRET_PATH.is_file():
        simplefin_url = audit.DEFAULT_SECRET_PATH.read_text(encoding="utf-8").strip()
    if not simplefin_url:
        raise SystemExit("Missing SIMPLEFIN_ACCESS_URL environment variable.")

    start = time.monotonic()
    client = sc.ServiceAccountSheetsClient.from_env()
    summary = run_sync(
        client,
        args.spreadsheet_id,
        simplefin_url,
        days=args.days,
        gemini_api_key=os.environ.get("GEMINI_API_KEY", "").strip(),
        dry_run=args.dry_run,
    )
    total_s = max(0.0, time.monotonic() - start)
    print(
        f"Sync complete (dry_run={summary['dry_run']}, duration_s={total_s:.2f}): "
        f"rules_processed={summary['rules_processed']}, "
        f"rules_for_review={summary['rules_for_review']}, "
        f"rules_skipped={summary['rules_skipped']}, "
        f"transactions_audited={summary['transactions_audited']}, "
        f"counts={summary['status_counts']}",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
