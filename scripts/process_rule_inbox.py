"""Process [WhichCard Rule] exception requests from Gmail or CLI into Merchant_Overrides.

Reads unread emails matching `subject:"[WhichCard Rule]" is:unread` from the
connected Gmail account (default: markgendein@gmail.com) or parses a direct
`--text` rule such as "Ca Del Sole is a restaurant", resolves the matching card
from the live Google Sheet rules, and optionally appends/updates the row in
`Merchant_Overrides` via `gsheets mutate batch`.
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
from typing import Any

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

import audit_transactions as audit  # noqa: E402

DEFAULT_GMAIL_ACCOUNT = "markgendein@gmail.com"
DEFAULT_SPREADSHEET_ID = audit.DEFAULT_SPREADSHEET_ID
OVERRIDE_HEADERS = [
    "Merchant Name",
    "Keywords / Aliases",
    "Best Card",
    "Effective Rate",
    "Backup Card",
    "MCC / Category Note",
]


def find_card_fuzzy(db: dict, raw_card: str) -> dict[str, str] | None:
    target = re.sub(r"\bcard\b", "", (raw_card or "").lower()).strip()
    if not target:
        return None
    cards = db.get("cards", [])
    for c in cards:
        if (c.get("Card Name") or "").lower().strip() == target:
            return c
    for c in cards:
        name = (c.get("Card Name") or "").lower()
        if target in name or name in target:
            return c
    tokens = [t for t in re.split(r"[^a-z0-9]+", target) if len(t) >= 3]
    if tokens:
        for c in cards:
            name = (c.get("Card Name") or "").lower()
            if all(t in name for t in tokens):
                return c
    return None


def parse_rule_text(
    raw_text: str,
    db: dict[str, list[dict[str, str]]],
    clues: list[dict],
) -> dict[str, str] | None:
    """Parse a natural-language exception or PWA email body into a Merchant_Overrides row."""
    text = (raw_text or "").strip()
    if not text:
        return None

    # If this is a structured PWA email, grab the Request: line first
    req_match = re.search(r"(?im)^Request:\s*(.+)$", text)
    primary = req_match.group(1).strip() if req_match else text.splitlines()[0].strip()
    cleaned = re.sub(r"[?.!]+$", "", primary).strip()

    # Pattern 1: "(Always) Use <Card> at/for/on <Merchant>"
    m = re.match(r"^(?:always\s+)?use\s+(.+?)\s+(?:at|for|on)\s+(.+)$", cleaned, re.I)
    if m:
        card = find_card_fuzzy(db, m.group(1))
        merchant = re.sub(r"\s+", " ", m.group(2).strip())
        if card and merchant:
            return {
                "Merchant Name": merchant,
                "Keywords / Aliases": merchant.lower(),
                "Best Card": card["Card Name"],
                "Effective Rate": card.get("Base Earn Rate", "See card details"),
                "Backup Card": "Citi Double Cash",
                "MCC / Category Note": f'Added via rule request: "{primary}"',
            }

    # Pattern 2: "Add override for <Merchant> as <Category/Card>"
    m = re.match(
        r"^(?:add\s+(?:a\s+)?(?:merchant\s+)?override\s+(?:for\s+)?)(.+?)\s+(?:as|is|->|to)\s+(?:an?\s+|the\s+)?(.+)$",
        cleaned,
        re.I,
    )
    if not m:
        # Pattern 3: "<Merchant> is (a/an/the)? <Category/Card>"
        m = re.match(
            r"^(.+?)\s+(?:is|codes\s+as|counts\s+as|should\s+be|should\s+use)\s+(?:an?\s+|the\s+)?(.+)$",
            cleaned,
            re.I,
        )
    if not m:
        return None

    merchant = re.sub(r"\s+", " ", m.group(1).strip())
    target = m.group(2).strip()
    if not merchant or not target:
        return None

    card = find_card_fuzzy(db, target)
    if card:
        return {
            "Merchant Name": merchant,
            "Keywords / Aliases": merchant.lower(),
            "Best Card": card["Card Name"],
            "Effective Rate": card.get("Base Earn Rate", "See card details"),
            "Backup Card": "Citi Double Cash",
            "MCC / Category Note": f'Added via rule request: "{primary}"',
        }

    # Resolve target as a category rule or clue phrase
    rec = audit.recommend_for_merchant(db, clues, target, target)
    if rec.get("source") != "Catch-All Default":
        return {
            "Merchant Name": merchant,
            "Keywords / Aliases": merchant.lower(),
            "Best Card": rec["bestCard"],
            "Effective Rate": rec["rate"],
            "Backup Card": rec.get("backupCard", ""),
            "MCC / Category Note": f'Classified as {rec["category"]} from request "{primary}". {rec.get("notes", "")}'.strip(),
        }
    return None


def build_override_batch(
    new_rows: list[dict[str, str]],
    existing_overrides: list[dict[str, str]],
) -> list[dict[str, Any]]:
    """Build gsheets mutate batch ops (update matching row in place or append)."""
    existing_idx = {
        (m.get("Merchant Name") or "").lower().strip(): i + 2
        for i, m in enumerate(existing_overrides)
    }
    ops: list[dict[str, Any]] = []
    to_append: list[list[str]] = []

    for row in new_rows:
        key = row["Merchant Name"].lower().strip()
        values = [row.get(col, "") for col in OVERRIDE_HEADERS]
        if key in existing_idx:
            row_num = existing_idx[key]
            ops.append(
                {
                    "op": "write",
                    "range": f"Merchant_Overrides!A{row_num}:F{row_num}",
                    "data": [values],
                }
            )
        else:
            to_append.append(values)

    if to_append:
        ops.append(
            {
                "op": "append",
                "range": "Merchant_Overrides!A1",
                "data": to_append,
            }
        )
    return ops


def fetch_unread_rule_emails(gmail_account: str, max_results: int = 10) -> list[tuple[str, str]]:
    """Return list of (message_id, plain_body) for unread [WhichCard Rule] emails."""
    gmail_bin = shutil.which("gmail")
    if not gmail_bin:
        raise RuntimeError("'gmail' CLI not found on PATH.")
    env = dict(os.environ)
    env["AGY_ACCOUNT"] = gmail_account

    search_proc = subprocess.run(
        [gmail_bin, "readonly", "search", 'subject:"[WhichCard Rule]" is:unread', "--max", str(max_results), "--json"],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    if search_proc.returncode != 0:
        raise RuntimeError(f"gmail search failed: {search_proc.stdout}\n{search_proc.stderr}")

    items = json.loads(search_proc.stdout or "[]")
    if isinstance(items, dict):
        items = items.get("messages", [])

    messages: list[tuple[str, str]] = []
    for item in items:
        msg_id = item.get("id") or item.get("ID")
        if not msg_id:
            continue
        get_proc = subprocess.run(
            [gmail_bin, "readonly", "get", str(msg_id)],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        if get_proc.returncode == 0:
            messages.append((str(msg_id), get_proc.stdout))
    return messages


def mark_emails_read(gmail_account: str, msg_ids: list[str]) -> None:
    gmail_bin = shutil.which("gmail")
    if not gmail_bin:
        return
    env = dict(os.environ)
    env["AGY_ACCOUNT"] = gmail_account
    for msg_id in msg_ids:
        subprocess.run(
            [gmail_bin, "mutate", "mark-read", msg_id],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Process WhichCard rule emails or CLI text into Merchant_Overrides."
    )
    parser.add_argument("--text", help='Parse a single rule directly (e.g., "Ca Del Sole is a restaurant")')
    parser.add_argument("--gmail-account", default=DEFAULT_GMAIL_ACCOUNT)
    parser.add_argument("--spreadsheet-id", default=DEFAULT_SPREADSHEET_ID)
    parser.add_argument("--offline-rules", action="store_true")
    parser.add_argument(
        "--batch-out",
        type=pathlib.Path,
        default=pathlib.Path.home() / ".bestcard" / "override_batch.json",
    )
    parser.add_argument("--apply", action="store_true", help="Write batch to Google Sheet and mark emails read")
    args = parser.parse_args()

    db, clues = audit.load_rules_db(offline=args.offline_rules)
    parsed_rows: list[dict[str, str]] = []
    processed_msg_ids: list[str] = []

    if args.text:
        row = parse_rule_text(args.text, db, clues)
        if not row:
            print(f'Could not automatically classify rule: "{args.text}"', file=sys.stderr)
            return 1
        parsed_rows.append(row)
    else:
        emails = fetch_unread_rule_emails(args.gmail_account)
        if not emails:
            print("No unread [WhichCard Rule] emails found.")
            return 0
        for msg_id, body in emails:
            row = parse_rule_text(body, db, clues)
            if row:
                parsed_rows.append(row)
                processed_msg_ids.append(msg_id)
            else:
                print(f"Skipping message {msg_id}: needs manual agent review.", file=sys.stderr)

    if not parsed_rows:
        print("No parseable rule updates found.")
        return 0

    ops = build_override_batch(parsed_rows, db.get("merchantOverrides", []))
    args.batch_out.parent.mkdir(parents=True, exist_ok=True)
    args.batch_out.write_text(json.dumps(ops, indent=2), encoding="utf-8")
    print(f"Prepared {len(parsed_rows)} Merchant_Overrides update(s) at {args.batch_out}:")
    for r in parsed_rows:
        print(f"  - {r['Merchant Name']} -> {r['Best Card']} ({r['Effective Rate']})")

    if args.apply:
        gsheets_bin = shutil.which("gsheets")
        if not gsheets_bin:
            raise SystemExit(f"'gsheets' CLI not on PATH. Batch JSON saved at {args.batch_out}.")
        proc = subprocess.run(
            [gsheets_bin, "mutate", "batch", args.spreadsheet_id, "-f", str(args.batch_out)],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise SystemExit(f"gsheets mutate batch failed:\n{proc.stdout}\n{proc.stderr}")
        print(proc.stdout.strip())
        if processed_msg_ids:
            mark_emails_read(args.gmail_account, processed_msg_ids)
            print(f"Marked {len(processed_msg_ids)} rule email(s) as read.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
