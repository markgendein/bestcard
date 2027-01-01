"""Process WhichCard exception requests from Google Sheet Form Responses, Gmail, or CLI.

Default mode reads unprocessed rows from `'Form Responses 1'!A1:D200` in the
shared Google Sheet (populated silently by the PWA via Google Forms), resolves
each request against the live Cards & Category_Rules tabs, appends/updates
`Merchant_Overrides`, and marks each processed form row as `Processed`.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from typing import Any

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

import audit_transactions as audit  # noqa: E402
import http_retry  # noqa: E402

DEFAULT_GMAIL_ACCOUNT = "markgendein@gmail.com"
DEFAULT_SPREADSHEET_ID = audit.DEFAULT_SPREADSHEET_ID
DEFAULT_INBOX_SHEET = "Form Responses 1"
OVERRIDE_HEADERS = [
    "Merchant Name",
    "Keywords / Aliases",
    "Best Card",
    "Effective Rate",
    "Backup Card",
    "MCC / Category Note",
    "Linked Category",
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


def is_fix_me_request(raw_text: str, details_json: str = "") -> bool:
    if (raw_text or "").strip().lower().startswith("[fix me]"):
        return True
    if details_json:
        try:
            d = json.loads(details_json)
            if isinstance(d, dict) and d.get("type") == "fix_me":
                return True
        except json.JSONDecodeError:
            pass
    return False


def parse_rule_text(
    raw_text: str,
    db: dict[str, list[dict[str, str]]],
    clues: list[dict],
    details_json: str = "",
    as_of: datetime.date | None = None,
) -> dict[str, str] | None:
    """Parse a natural-language exception (plus optional PWA Details JSON) into a Merchant_Overrides row."""
    text = (raw_text or "").strip()
    if not text and not details_json:
        return None

    # Handle [FIX ME] structured payloads cleanly
    if details_json:
        try:
            d = json.loads(details_json)
            if isinstance(d, dict) and d.get("type") == "fix_me":
                suggested = d.get("suggestedOverride")
                if isinstance(suggested, dict) and suggested.get("merchantName") and suggested.get("bestCard"):
                    return {
                        "Merchant Name": str(suggested["merchantName"]).strip(),
                        "Keywords / Aliases": str(suggested.get("keywords") or suggested["merchantName"]).strip().lower(),
                        "Best Card": str(suggested["bestCard"]).strip(),
                        "Effective Rate": str(suggested.get("rate") or "").strip(),
                        "Backup Card": str(suggested.get("backupCard") or "").strip(),
                        "MCC / Category Note": str(suggested.get("note") or f'Fix Me feedback: "{d.get("feedback", "")}"').strip(),
                        "Linked Category": str(suggested.get("linkedCategory") or "").strip(),
                    }
                feedback = str(d.get("feedback") or "").strip()
                cleaned_fb = re.sub(r"^(?:wrong\s+category\s*[—–\-:]\s*)", "", feedback, flags=re.I)
                cleaned_fb = re.sub(r"^this\s+", "", cleaned_fb, flags=re.I).strip()
                query = str(d.get("query") or "").strip()
                # Try parsing direct merchant override phrases inside Fix Me feedback
                for candidate in (
                    f"{query} {cleaned_fb}" if query and re.match(r"^(?:is|codes\s+as|counts\s+as|should\s+be|should\s+use)\b", cleaned_fb, re.I) else "",
                    f"{cleaned_fb} at {query}" if query and re.match(r"^(?:always\s+)?use\s+", cleaned_fb, re.I) and not re.search(r"\b(?:at|for|on)\b", cleaned_fb, re.I) else "",
                    cleaned_fb,
                    feedback,
                ):
                    if candidate:
                        parsed_fb = parse_rule_text(candidate, db, clues, details_json="", as_of=as_of)
                        if parsed_fb:
                            return parsed_fb
                return None
        except json.JSONDecodeError:
            pass

    if text.lower().startswith("[fix me]"):
        # Unstructured [FIX ME] prefix without JSON details: strip prefix and try parsing
        stripped = re.sub(r"^\[fix me\]\s*", "", text, flags=re.I)
        if ":" in stripped:
            q_part, fb_part = [p.strip() for p in stripped.split(":", 1)]
            for candidate in (
                fb_part,
                f"{q_part} {fb_part}" if q_part and re.match(r"^(?:is|codes\s+as|should\s+be|should\s+use)\b", fb_part, re.I) else "",
                f"{fb_part} at {q_part}" if q_part and re.match(r"^(?:always\s+)?use\s+", fb_part, re.I) and not re.search(r"\b(?:at|for|on)\b", fb_part, re.I) else "",
            ):
                if candidate:
                    parsed_fb = parse_rule_text(candidate, db, clues, details_json="")
                    if parsed_fb:
                        return parsed_fb
        return None

    # If this is a structured email body, grab the Request: line first
    req_match = re.search(r"(?im)^Request:\s*(.+)$", text)
    primary = req_match.group(1).strip() if req_match else (text.splitlines()[0].strip() if text else "")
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

    if m:
        merchant = re.sub(r"\s+", " ", m.group(1).strip())
        target = m.group(2).strip()
        if merchant and target:
            if re.match(r"^(?:which|what|where|who|how|wrong category|matching bug|this|it|that)\b", merchant, re.I):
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
                    "Linked Category": "",
                }

            rec = audit.recommend_for_merchant(db, clues, target, target, as_of=as_of)
            if rec.get("source") != "Catch-All Default":
                return {
                    "Merchant Name": merchant,
                    "Keywords / Aliases": merchant.lower(),
                    "Best Card": rec["bestCard"],
                    "Effective Rate": rec["rate"],
                    "Backup Card": rec.get("backupCard", ""),
                    "MCC / Category Note": f'Classified as {rec["category"]} from request "{primary}". {rec.get("notes", "")}'.strip(),
                    "Linked Category": rec.get("category", ""),
                }

    # Fallback: use structured Details JSON submitted by the PWA if it already resolved a card
    if details_json:
        try:
            d = json.loads(details_json)
            if isinstance(d, dict) and d.get("merchantName") and d.get("bestCard"):
                return {
                    "Merchant Name": str(d["merchantName"]).strip(),
                    "Keywords / Aliases": str(d.get("keywords") or d["merchantName"]).strip().lower(),
                    "Best Card": str(d["bestCard"]).strip(),
                    "Effective Rate": str(d.get("rate") or "").strip(),
                    "Backup Card": str(d.get("backupCard") or "").strip(),
                    "MCC / Category Note": str(d.get("note") or f'Added via rule request: "{primary}"').strip(),
                }
        except json.JSONDecodeError:
            pass
    return None


def classify_rule_with_gemini(
    raw_text: str,
    db: dict[str, list[dict[str, str]]],
    api_key: str,
    model: str = "gemini-flash-latest",
) -> dict[str, str] | None:
    """Optional Gemini REST fallback for free-form exception requests."""
    if not api_key or not raw_text.strip():
        return None
    card_names = [c.get("Card Name", "") for c in db.get("cards", []) if c.get("Card Name")]
    rules_summary = [
        {
            "Category": r.get("Category", ""),
            "BestCard": r.get("#1 Best Card", ""),
            "Rate": r.get("#1 Earn Rate", ""),
            "Backup": r.get("#2 Best Card", ""),
        }
        for r in db.get("categoryRules", [])
    ]
    prompt = (
        "Convert the household credit card exception request into a JSON object for Merchant_Overrides.\n"
        f"Available Cards: {json.dumps(card_names)}\n"
        f"Current Category Rules: {json.dumps(rules_summary)}\n"
        f"User Request: {raw_text.strip()}\n\n"
        "Return ONLY valid JSON with exact keys: "
        '"Merchant Name", "Keywords / Aliases", "Best Card", "Effective Rate", "Backup Card", "MCC / Category Note". '
        '"Best Card" MUST be one of Available Cards.'
    )
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"responseMimeType": "application/json", "temperature": 0.1},
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json", "User-Agent": "BestCardSync/1.0"},
    )
    try:
        _, raw_bytes = http_retry.urlopen_with_retry(
            req,
            service="gemini",
            operation=f"POST models/{model}:generateContent",
            timeout=http_retry.DEFAULT_TIMEOUT_SECONDS,
            max_retries=http_retry.DEFAULT_MAX_RETRIES,
        )
        body = json.loads(raw_bytes.decode("utf-8"))
        text = body["candidates"][0]["content"]["parts"][0]["text"]
        parsed = json.loads(text)
    except Exception as exc:
        print(f"Warning: Gemini fallback failed ({exc})", file=sys.stderr)
        return None

    if not isinstance(parsed, dict) or not parsed.get("Merchant Name") or not parsed.get("Best Card"):
        return None
    if parsed["Best Card"] not in card_names:
        fuzzy = find_card_fuzzy(db, str(parsed["Best Card"]))
        if not fuzzy:
            return None
        parsed["Best Card"] = fuzzy["Card Name"]
    return {col: str(parsed.get(col, "")).strip() for col in OVERRIDE_HEADERS}


def build_override_batch(
    new_rows: list[dict[str, str]],
    existing_overrides: list[dict[str, str]],
    processed_sheet_rows: list[int] | None = None,
    review_sheet_rows: list[int] | None = None,
    inbox_sheet: str = DEFAULT_INBOX_SHEET,
    status_label: str | None = None,
) -> list[dict[str, Any]]:
    """Build gsheets mutate batch ops for Merchant_Overrides + marking Form Responses status."""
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
                    "range": f"Merchant_Overrides!A{row_num}:G{row_num}",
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

    today_str = datetime.date.today().isoformat()
    if processed_sheet_rows:
        label = status_label or f"Processed ({today_str})"
        for row_num in processed_sheet_rows:
            ops.append(
                {
                    "op": "write",
                    "range": f"'{inbox_sheet}'!D{row_num}",
                    "data": [[label]],
                }
            )
    if review_sheet_rows:
        review_label = f"Needs Code Review ({today_str})"
        for row_num in review_sheet_rows:
            ops.append(
                {
                    "op": "write",
                    "range": f"'{inbox_sheet}'!D{row_num}",
                    "data": [[review_label]],
                }
            )
    return ops


def read_json_auto_encoding(path: pathlib.Path) -> Any:
    raw = path.read_bytes()
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = raw.decode("utf-16")
    else:
        text = raw.decode("utf-8-sig")
    return json.loads(text)


def extract_pending_rows_from_matrix(rows: list[list[Any]]) -> list[tuple[int, str, str]]:
    pending: list[tuple[int, str, str]] = []
    for idx, row in enumerate(rows[1:], start=2):
        request_text = str(row[1]).strip() if len(row) > 1 and row[1] else ""
        details_text = str(row[2]).strip() if len(row) > 2 and row[2] else ""
        status_text = str(row[3]).strip().lower() if len(row) > 3 and row[3] else ""
        if not request_text:
            continue
        if (
            status_text.startswith("processed")
            or status_text.startswith("ignored")
            or status_text.startswith("needs code review")
            or status_text.startswith("resolved")
        ):
            continue
        pending.append((idx, request_text, details_text))
    return pending


def fetch_unprocessed_sheet_rows(
    spreadsheet_id: str,
    inbox_sheet: str = DEFAULT_INBOX_SHEET,
    inbox_json_path: pathlib.Path | None = None,
) -> list[tuple[int, str, str]]:
    """Return list of (1-based row_num, request_text, details_json) not yet marked Processed."""
    if inbox_json_path:
        return extract_pending_rows_from_matrix(read_json_auto_encoding(inbox_json_path))
    gsheets_bin = shutil.which("gsheets")
    if not gsheets_bin:
        raise RuntimeError("'gsheets' CLI not found on PATH.")
    proc = subprocess.run(
        [gsheets_bin, "readonly", "read", spreadsheet_id, f"'{inbox_sheet}'!A1:D200", "--json"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"gsheets read failed: {proc.stdout}\n{proc.stderr}")
    return extract_pending_rows_from_matrix(json.loads(proc.stdout or "[]"))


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
        description="Process WhichCard rule requests from Form Responses 1, Gmail, or CLI."
    )
    parser.add_argument("--source", choices=("sheet", "gmail"), default="sheet")
    parser.add_argument("--text", help='Parse a single rule directly (e.g., "Ca Del Sole is a restaurant")')
    parser.add_argument("--inbox-sheet", default=DEFAULT_INBOX_SHEET)
    parser.add_argument("--inbox-json", type=pathlib.Path, help="Pre-fetched Form Responses JSON file from gsheets readonly read --json")
    parser.add_argument("--gmail-account", default=DEFAULT_GMAIL_ACCOUNT)
    parser.add_argument("--spreadsheet-id", default=DEFAULT_SPREADSHEET_ID)
    parser.add_argument("--offline-rules", action="store_true")
    parser.add_argument(
        "--batch-out",
        type=pathlib.Path,
        default=pathlib.Path.home() / ".bestcard" / "override_batch.json",
    )
    parser.add_argument("--apply", action="store_true", help="Write batch to Google Sheet and mark items processed")
    args = parser.parse_args()

    db, clues = audit.load_rules_db(offline=args.offline_rules)
    parsed_rows: list[dict[str, str]] = []
    processed_sheet_rows: list[int] = []
    processed_msg_ids: list[str] = []

    if args.text:
        row = parse_rule_text(args.text, db, clues)
        if not row:
            print(f'Could not automatically classify rule: "{args.text}"', file=sys.stderr)
            return 1
        parsed_rows.append(row)
    elif args.source == "sheet":
        pending = fetch_unprocessed_sheet_rows(
            args.spreadsheet_id, args.inbox_sheet, inbox_json_path=args.inbox_json
        )
        if not pending:
            print(f"No unprocessed requests in '{args.inbox_sheet}'.")
            return 0
        for row_num, req_text, details_text in pending:
            row = parse_rule_text(req_text, db, clues, details_json=details_text)
            if row:
                parsed_rows.append(row)
                processed_sheet_rows.append(row_num)
            else:
                print(f"Row {row_num} needs manual agent review: {req_text!r}", file=sys.stderr)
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

    ops = build_override_batch(
        parsed_rows,
        db.get("merchantOverrides", []),
        processed_sheet_rows=processed_sheet_rows,
        inbox_sheet=args.inbox_sheet,
    )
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
