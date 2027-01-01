"""Audit recent SimpleFIN credit card transactions against Which Card? rules.

Reads the SimpleFIN Access URL from SIMPLEFIN_ACCESS_URL or
~/.bestcard/simplefin_access_url.txt, fetches recent transactions (or reads a
saved snapshot with --snapshot), compares each charge against the household's
Google Sheet rules, and optionally syncs findings to the Audit_Findings tab.
"""

from __future__ import annotations

import argparse
import base64
import calendar
import csv
import datetime
import io
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import time
import unicodedata
import urllib.parse
import urllib.request
from typing import Any, Callable

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import http_retry  # noqa: E402

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
INDEX_HTML = (
    REPO_ROOT / "public" / "index.html"
    if (REPO_ROOT / "public" / "index.html").is_file()
    else REPO_ROOT / "index.html"
)
DEFAULT_SECRET_PATH = pathlib.Path.home() / ".bestcard" / "simplefin_access_url.txt"
DEFAULT_ACCOUNT_MAP_PATH = pathlib.Path.home() / ".bestcard" / "account_map.json"
DEFAULT_SPREADSHEET_ID = "1Bv3QU-Ufbz73ZX9ntPx3gPtH3oZMkNfCoG4IqLrQOcI"

AUDIT_HEADERS = [
    "Date",
    "Amount",
    "Merchant",
    "Matched Category",
    "Card Used",
    "Cardholder",
    "Recommended Card",
    "Recommended Rate",
    "Status",
    "Missed Cash Back",
    "Notes",
    "Audited At",
]

SKIP_ACCOUNT_KEYWORDS = (
    "checking",
    "savings",
    "brokerage",
    "mark_yael (5607)",
)

SKIP_TXN_KEYWORDS = (
    "payment thank you",
    "autopay",
    "online payment",
    "automatic payment",
    "zelle",
    "venmo",
    "interest charge",
    "annual membership fee",
)


def extract_js_literal(script_text: str, const_name: str) -> Any:
    """Extract a JSON-compatible JS object/array assigned to `const <name> = ...;`."""
    pattern = rf"const\s+{re.escape(const_name)}\s*=\s*"
    match = re.search(pattern, script_text)
    if not match:
        raise ValueError(f"Could not find const {const_name} in {INDEX_HTML}")
    start = match.end()
    opening = script_text[start]
    closing = "}" if opening == "{" else "]"
    depth = 0
    in_str = False
    quote_char = ""
    escaped = False
    for idx in range(start, len(script_text)):
        ch = script_text[idx]
        if in_str:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote_char:
                in_str = False
        else:
            if ch in ('"', "'"):
                in_str = True
                quote_char = ch
            elif ch == opening:
                depth += 1
            elif ch == closing:
                depth -= 1
                if depth == 0:
                    raw = script_text[start : idx + 1]
                    cleaned_lines = [
                        re.sub(r"^\s*//.*$", "", line) for line in raw.splitlines()
                    ]
                    cleaned = "\n".join(cleaned_lines)
                    cleaned = re.sub(
                        r"([{\[,]\s*)([A-Za-z_][A-Za-z0-9_]*)(\s*:)",
                        r'\1"\2"\3',
                        cleaned,
                    )
                    return json.loads(cleaned)
    raise ValueError(f"Unterminated literal for {const_name}")


def load_index_metadata(index_path: pathlib.Path = INDEX_HTML) -> tuple[dict, list, dict]:
    """Read optional CSV_URLS, MERCHANT_CATEGORY_CLUES, and FALLBACK_DB from index.html."""
    html_text = index_path.read_text(encoding="utf-8")
    try:
        csv_urls = extract_js_literal(html_text, "CSV_URLS")
    except ValueError:
        csv_urls = {}
    clues = extract_js_literal(html_text, "MERCHANT_CATEGORY_CLUES")
    fallback_db = extract_js_literal(html_text, "FALLBACK_DB")
    return csv_urls, clues, fallback_db


def parse_csv_rows(csv_text: str) -> list[dict[str, str]]:
    reader = csv.DictReader(io.StringIO(csv_text))
    rows = []
    for row in reader:
        cleaned = {
            (k.strip() if k else ""): (v.strip() if v else "")
            for k, v in row.items()
            if k
        }
        if any(cleaned.values()):
            rows.append(cleaned)
    return rows


def fetch_text(url: str, timeout: int = 20) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "BestCardAudit/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8")


def load_rules_via_gsheets(spreadsheet_id: str = DEFAULT_SPREADSHEET_ID) -> dict[str, list[dict[str, str]]] | None:
    gsheets_bin = shutil.which("gsheets")
    if not gsheets_bin:
        return None
    proc = subprocess.run(
        [gsheets_bin, "readonly", "read-all", spreadsheet_id, "--json"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout:
        return None
    parts = re.split(r"^--- (.+?) ---\s*$", proc.stdout, flags=re.M)
    tabs: dict[str, list[list[Any]]] = {}
    for i in range(1, len(parts), 2):
        try:
            tabs[parts[i]] = json.loads(parts[i + 1])
        except json.JSONDecodeError:
            continue

    def rows_to_dicts(rows: list[list[Any]]) -> list[dict[str, str]]:
        if len(rows) < 2:
            return []
        headers = [str(h).strip() for h in rows[0]]
        out = []
        for r in rows[1:]:
            obj = {headers[j]: (str(r[j]).strip() if j < len(r) and r[j] is not None else "") for j in range(len(headers)) if headers[j]}
            if any(obj.values()):
                out.append(obj)
        return out

    cards = [c for c in rows_to_dicts(tabs.get("Cards", [])) if c.get("Card Name")]
    if not cards:
        return None
    return {
        "cards": cards,
        "categoryRules": [r for r in rows_to_dicts(tabs.get("Category_Rules", [])) if r.get("Category")],
        "merchantOverrides": [m for m in rows_to_dicts(tabs.get("Merchant_Overrides", [])) if m.get("Merchant Name")],
    }


def load_rules_db(offline: bool = False) -> tuple[dict[str, list[dict[str, str]]], list[dict]]:
    csv_urls, clues, fallback_db = load_index_metadata()
    if offline:
        return fallback_db, clues
    gsheets_db = load_rules_via_gsheets()
    if gsheets_db:
        return (
            {
                "cards": gsheets_db["cards"],
                "categoryRules": gsheets_db["categoryRules"] or fallback_db["categoryRules"],
                "merchantOverrides": gsheets_db["merchantOverrides"] or fallback_db["merchantOverrides"],
            },
            clues,
        )
    try:
        cards = [
            r for r in parse_csv_rows(fetch_text(csv_urls["cards"])) if r.get("Card Name")
        ]
        rules = [
            r
            for r in parse_csv_rows(fetch_text(csv_urls["categoryRules"]))
            if r.get("Category")
        ]
        overrides = [
            r
            for r in parse_csv_rows(fetch_text(csv_urls["merchantOverrides"]))
            if r.get("Merchant Name")
        ]
        if cards:
            return (
                {
                    "cards": cards,
                    "categoryRules": rules or fallback_db["categoryRules"],
                    "merchantOverrides": overrides or fallback_db["merchantOverrides"],
                },
                clues,
            )
    except Exception as exc:
        print(f"Warning: live sheet CSV fetch failed ({exc}); using FALLBACK_DB.", file=sys.stderr)
    return fallback_db, clues


def fetch_simplefin_accounts(
    access_url: str,
    days: int = 14,
    *,
    timeout: float = http_retry.DEFAULT_TIMEOUT_SECONDS,
    max_retries: int = http_retry.DEFAULT_MAX_RETRIES,
    backoff_seconds: tuple[float, ...] = http_retry.DEFAULT_BACKOFF_SECONDS,
    opener: Callable[..., Any] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    log_fn: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    parts = urllib.parse.urlsplit(access_url.strip())
    host = parts.hostname or ""
    if parts.port:
        host = f"{host}:{parts.port}"
    base = urllib.parse.urlunsplit((parts.scheme, host, parts.path.rstrip("/"), "", ""))
    auth_bytes = f"{parts.username or ''}:{parts.password or ''}".encode("utf-8")
    auth_hdr = "Basic " + base64.b64encode(auth_bytes).decode("ascii")
    start_ts = int(
        (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=days)).timestamp()
    )
    url = f"{base}/accounts?start-date={start_ts}"
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": auth_hdr,
            "User-Agent": "BestCardAudit/1.0",
            "Accept": "application/json",
        },
    )
    _, raw = http_retry.urlopen_with_retry(
        req,
        service="simplefin",
        operation=f"GET /accounts?days={days}",
        timeout=timeout,
        max_retries=max_retries,
        backoff_seconds=backoff_seconds,
        opener=opener,
        sleep_fn=sleep_fn,
        log_fn=log_fn,
    )
    return json.loads(raw.decode("utf-8"))


def load_account_map(path: pathlib.Path = DEFAULT_ACCOUNT_MAP_PATH) -> dict[str, str]:
    if path.is_file():
        return json.loads(path.read_text(encoding="utf-8"))
    return {}


def map_account_to_card(account: dict[str, Any], custom_map: dict[str, str]) -> str | None:
    """Return canonical Card Name from Cards tab, or None to skip non-credit accounts."""
    acc_id = str(account.get("id") or "")
    name = str(account.get("name") or "")
    org_name = str((account.get("org") or {}).get("name") or "")
    org_domain = str((account.get("org") or {}).get("domain") or "")

    for key in (acc_id, name):
        if key in custom_map:
            mapped = custom_map[key]
            return None if mapped.upper() == "SKIP" else mapped

    combined = f"{name} {org_name} {org_domain}".lower()
    if any(k in combined for k in SKIP_ACCOUNT_KEYWORDS):
        return None

    # Exact household card matchers
    if "aaa" in combined or "comenity" in combined:
        return "AAA Daily Advantage"
    if "amazon" in combined and "chase" in combined:
        return "Amazon Prime Visa"
    if "blue cash everyday" in combined or ("american express" in combined and "blue cash" in combined):
        return "Amex Blue Cash Everyday"
    if "freedom flex" in combined:
        return "Chase Freedom Flex"
    if "unlimited" in combined and "chase" in combined:
        return "Chase Freedom Unlimited"
    if "freedom" in combined and "chase" in combined:
        return "Chase Freedom (Legacy)"
    if "sapphire" in combined and "chase" in combined:
        return "Chase Sapphire Preferred"
    if "discover" in combined:
        return "Discover It"
    if "bofa" in combined or "bank of america" in combined:
        return "BofA Custom Cash"
    if "sam's club" in combined or "sam’s club" in combined or "samsclub" in combined:
        return "Sam's Club Mastercard"
    if "custom cash" in combined and "citi" in combined:
        return "Citi Custom Cash"
    if "double cash" in combined and "citi" in combined:
        return "Citi Double Cash"
    if "fidelity" in combined:
        return "Fidelity Rewards Visa Signature"
    if "onepay" in combined:
        return "OnePay CashRewards Card"
    return name or acc_id


DEAL_MONTHS = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6,
    "jul": 7, "july": 7, "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
}


def normalize_match_text(text: str) -> str:
    """Normalize curly apostrophes, diacritics, and spacing for reliable merchant matching."""
    decomposed = unicodedata.normalize("NFKD", str(text or ""))
    no_marks = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    no_quotes = re.sub(r"['’‘`´\"“”]", "", no_marks)
    no_dashes = re.sub(r"[–—]", "-", no_quotes)
    return re.sub(r"\s+", " ", no_dashes).lower().strip()


def is_deal_active(rate_text: str, as_of: datetime.date | None = None) -> bool:
    """Return False if a rate/card string is strictly tied to a future or expired promo window."""
    s = (rate_text or "").strip()
    if not s or re.search(r"\b(ongoing|year-round)\b", s, re.I):
        return True
    today = as_of or datetime.date.today()

    q_match = re.search(r"\bQ([1-4])\s+(20\d{2})\b", s, re.I)
    if q_match:
        q = int(q_match.group(1))
        yr = int(q_match.group(2))
        start_month = (q - 1) * 3 + 1
        end_month = start_month + 2
        start = datetime.date(yr, start_month, 1)
        end = datetime.date(yr, end_month, calendar.monthrange(yr, end_month)[1])
        return start <= today <= end

    thru_match = re.search(r"\bthrough\s+([A-Za-z]+)\s+(\d{1,2})(?:,?\s*(20\d{2}))?", s, re.I)
    if thru_match:
        m_idx = DEAL_MONTHS.get(thru_match.group(1).lower())
        if m_idx:
            day = int(thru_match.group(2))
            yr = int(thru_match.group(3)) if thru_match.group(3) else today.year
            end = datetime.date(yr, m_idx, day)
            return today <= end
    return True


GENERIC_CATEGORY_STOPWORDS = {
    "service", "services", "store", "stores", "shop", "shops", "club", "clubs",
    "card", "cards", "charge", "live", "select", "online", "local", "everywhere",
    "else", "other", "general", "all", "inc", "llc", "corp", "payment", "payments",
    "usa", "us", "postal", "market",
}


def get_card_preference(db: dict, card_name: str) -> float:
    """Return numeric Preference rank from Cards tab (lower = more preferred; inf if unset)."""
    clean = normalize_match_text(re.sub(r"\([^)]*\)", "", card_name or ""))
    if not clean:
        return float("inf")
    for c in db.get("cards", []):
        n = normalize_match_text(c.get("Card Name", ""))
        if n and (n == clean or clean.startswith(n) or n.startswith(clean)):
            raw_pref = str(c.get("Preference") or "").strip()
            try:
                val = float(raw_pref)
                if val > 0:
                    return val
            except ValueError:
                pass
            return float("inf")
    return float("inf")


def pick_preferred_card(db: dict, card_field: str) -> tuple[str, list[str], float]:
    raw = (card_field or "").strip()
    if not raw or "/" not in raw:
        return raw, [], get_card_preference(db, raw)
    parts = [p.strip() for p in raw.split("/") if p.strip()]
    if len(parts) < 2:
        return raw, [], get_card_preference(db, raw)
    ranked = sorted(
        [(get_card_preference(db, p), idx, p) for idx, p in enumerate(parts)]
    )
    chosen = ranked[0][2]
    others = [item[2] for item in ranked[1:]]
    return chosen, others, ranked[0][0]


def _resolve_rule_for_date(
    db: dict,
    rule: dict[str, str],
    source: str,
    cat_label: str,
    as_of: datetime.date | None,
) -> dict[str, str]:
    primary_raw = rule.get("#1 Best Card", "")
    primary_rate = rule.get("#1 Earn Rate", "")
    secondary_raw = rule.get("#2 Best Card", "")
    secondary_rate = rule.get("#2 Earn Rate", "")

    st1 = is_deal_active(f"{primary_raw} {primary_rate}", as_of)
    st2 = is_deal_active(f"{secondary_raw} {secondary_rate}", as_of)
    chosen1, others1, pref1 = pick_preferred_card(db, primary_raw)
    chosen2, others2, pref2 = pick_preferred_card(db, secondary_raw)

    if not st1 and secondary_raw:
        return {
            "source": source,
            "category": cat_label,
            "bestCard": chosen2,
            "rate": secondary_rate,
            "backupCard": " / ".join(others2),
            "backupRate": secondary_rate if others2 else "",
            "notes": f"Skipped inactive promo ({primary_raw} {primary_rate}). {rule.get('#2 Key Condition / Notes', '')}".strip(),
        }

    # Soft tie-breaker: if #1 and #2 are both active and earn the exact same numeric rate, lower Preference wins
    r1 = parse_rate_pct(primary_rate)
    r2 = parse_rate_pct(secondary_rate)
    if st1 and st2 and secondary_raw and r1 is not None and r2 is not None and r1 == r2 and pref2 < pref1:
        return {
            "source": source,
            "category": cat_label,
            "bestCard": chosen2,
            "rate": secondary_rate,
            "backupCard": chosen1,
            "backupRate": primary_rate,
            "notes": f"Tie-breaker: preferred card (Pref #{pref2:g}). {rule.get('#2 Key Condition / Notes', '')}".strip(),
        }

    backup_str = (
        f"{chosen2}{' / ' + ' / '.join(others2) if others2 else ''}"
        if secondary_raw
        else (" / ".join(others1) if others1 else "")
    )
    return {
        "source": source,
        "category": cat_label,
        "bestCard": chosen1,
        "rate": primary_rate,
        "backupCard": backup_str,
        "backupRate": secondary_rate if secondary_raw else (primary_rate if others1 else ""),
        "notes": rule.get("#1 Key Condition / Notes", ""),
    }


def clean_merchant_text(payee: str, description: str) -> str:
    """Build a readable merchant label from payee + statement description."""
    p = (payee or "").strip()
    d = re.sub(r"\s+", " ", (description or "").strip())
    if p and len(p) >= 3 and p.lower() not in {"purchase", "pos", "debit", "sole"}:
        return p
    return d or p or "Unknown Merchant"


def find_cardholder(db: dict, card_name: str) -> str:
    target = (card_name or "").lower().strip()
    for c in db.get("cards", []):
        if (c.get("Card Name") or "").lower().strip() == target:
            return c.get("Cardholder", "")
    return ""


def find_category_rule(db: dict, needle: str) -> dict[str, str] | None:
    target = (needle or "").lower().strip()
    if not target:
        return None
    for r in db.get("categoryRules", []):
        if target in (r.get("Category") or "").lower():
            return r
    return None


def infer_category(db: dict, clues: list[dict], query_lower: str) -> tuple[dict[str, str], str] | None:
    q_norm = normalize_match_text(query_lower)
    for clue in clues:
        for kw in clue.get("keywords", []):
            kw_norm = normalize_match_text(kw)
            escaped = re.escape(kw_norm)
            if len(kw_norm) <= 3:
                hit = bool(re.search(rf"(^|\b|\s){escaped}(\b|\s|$)", q_norm, re.I))
            else:
                hit = kw_norm in q_norm
            if hit:
                rule = find_category_rule(db, clue["categoryMatch"])
                if rule:
                    return rule, rule.get("Category") or clue.get("label", "")

    # Statement POS prefix fallback: Toast (TST*) is overwhelmingly dining/restaurants
    if re.search(r"(^|\b)tst\*", q_norm):
        rule = find_category_rule(db, "dining")
        if rule:
            return rule, rule.get("Category", "Dining / Restaurants")

    # Token fallback against meaningful whole words in category names only (avoid generic stopwords like "service")
    tokens = [
        t
        for t in re.split(r"[^a-z0-9]+", q_norm)
        if len(t) >= 4 and t not in GENERIC_CATEGORY_STOPWORDS
    ]
    for rule in db.get("categoryRules", []):
        cat_words = {
            w
            for w in re.split(r"[^a-z0-9]+", normalize_match_text(rule.get("Category", "")))
            if len(w) >= 4 and w not in GENERIC_CATEGORY_STOPWORDS
        }
        if any(t in cat_words for t in tokens):
            return rule, rule.get("Category", "")
    return None


def recommend_for_merchant(
    db: dict,
    clues: list[dict],
    payee: str,
    description: str,
    as_of: datetime.date | None = None,
) -> dict[str, str]:
    """Mirror index.html lookup order: Override -> Category Rule -> Inference -> Catch-All."""
    query = normalize_match_text(f"{payee or ''} {description or ''}")

    # 1. Explicit Merchant Overrides (longest merchant name first)
    sorted_overrides = sorted(
        db.get("merchantOverrides", []),
        key=lambda m: len(m.get("Merchant Name", "")),
        reverse=True,
    )
    for m in sorted_overrides:
        name = normalize_match_text(m.get("Merchant Name", ""))
        aliases = [
            normalize_match_text(s)
            for s in (m.get("Keywords / Aliases") or "").split(",")
            if s.strip()
        ]
        terms = [t for t in [name, *aliases] if t and len(t) >= 3]
        for term in terms:
            if len(term) <= 3:
                matched = bool(re.search(rf"(^|\b){re.escape(term)}(\b|$)", query))
            else:
                matched = term in query
            if matched:
                linked_cat = (m.get("Linked Category") or "").strip()
                if linked_cat:
                    linked_rule = find_category_rule(db, linked_cat)
                    if linked_rule:
                        cat_label = linked_rule.get("Category", linked_cat)
                        active = _resolve_rule_for_date(db, linked_rule, "Merchant Override", cat_label, as_of)
                        own_note = (m.get("MCC / Category Note") or "").strip()
                        base_note = active.get("notes", "")
                        notes = f"{own_note} {base_note}".strip() if own_note and own_note not in base_note else (own_note or base_note)
                        active["notes"] = notes
                        if not active.get("backupCard"):
                            active["backupCard"] = m.get("Backup Card", "")
                        return active
                best_card = m.get("Best Card", "")
                rate = m.get("Effective Rate", "")
                backup = m.get("Backup Card", "")
                if not is_deal_active(f"{best_card} {rate}", as_of) and backup:
                    clean_backup = re.sub(r"\s*\([^)]*\)\s*$", "", backup).strip()
                    rate_m = re.search(r"\(([^)]+)\)", backup)
                    return {
                        "source": "Merchant Override",
                        "category": m.get("Merchant Name", ""),
                        "bestCard": clean_backup or backup,
                        "rate": rate_m.group(1) if rate_m else "",
                        "backupCard": "",
                        "backupRate": "",
                        "notes": m.get("MCC / Category Note", ""),
                    }
                return {
                    "source": "Merchant Override",
                    "category": m.get("Merchant Name", ""),
                    "bestCard": best_card,
                    "rate": rate,
                    "backupCard": backup,
                    "backupRate": "",
                    "notes": m.get("MCC / Category Note", ""),
                }

    # 2. Direct Category_Rules match
    for r in db.get("categoryRules", []):
        cat = normalize_match_text(r.get("Category", ""))
        words = [
            w.strip()
            for w in re.split(r"[/(),&]+", cat)
            if len(w.strip()) >= 4
        ]
        if (cat and cat in query) or any(
            re.search(rf"(^|\b){re.escape(w)}(\b|$)", query) for w in words
        ):
            return _resolve_rule_for_date(db, r, "Category Rule", r.get("Category", ""), as_of)

    # 3. Merchant-to-Category inference
    inferred = infer_category(db, clues, query)
    if inferred:
        r, cat_label = inferred
        return _resolve_rule_for_date(db, r, "Inferred Category", cat_label, as_of)

    # 4. Catch-All fallback
    catch_all = (
        next(
            (
                r
                for r in db.get("categoryRules", [])
                if "everywhere else" in (r.get("Category") or "").lower()
            ),
            {},
        )
        or {}
    )
    resolved_catch = _resolve_rule_for_date(
        db, catch_all, "Catch-All Default", "Uncategorized / General Spend", as_of
    )
    if not resolved_catch["bestCard"]:
        resolved_catch["bestCard"] = "OnePay CashRewards Card"
        resolved_catch["rate"] = "3% through Jan 31, 2027"
        resolved_catch["backupCard"] = "Citi Double Cash"
        resolved_catch["backupRate"] = "2%"
    resolved_catch["notes"] = "No specific bonus category matched; catch-all card applies."
    return resolved_catch


def parse_rate_pct(rate_text: str) -> float | None:
    """Parse leading percentage or point multiplier (e.g. '7% ...', '3x') as a numeric percent."""
    text = (rate_text or "").strip()
    if not text or text.startswith("$"):
        return None
    m = re.search(r"(\d+(?:\.\d+)?)\s*(?:%|x\b)", text, re.I)
    return float(m.group(1)) if m else None


def _extract_quarter_segments(text: str, year: int, q_num: int) -> list[str]:
    """Extract rotating category list strings for a specific (year, quarter) from card text."""
    if not text:
        return []
    hits: list[str] = []
    # Pattern 1: "Q4 2026=Dining, Grocery" or "Q4 2026: Restaurants, Utilities"
    for m in re.finditer(rf"\bq{q_num}\s+{year}\s*[:=]\s*([^.;)]+)", text, re.I):
        hits.append(m.group(1).strip().lower())
    # Pattern 2: "2026 Q Categories: Q1=...; Q4=Dining, Grocery, Donations."
    for block in re.finditer(
        rf"\b{year}\s+q(?:uarter(?:ly)?)?\s*categories\s*[:=]\s*([^.)]+)",
        text,
        re.I,
    ):
        for m in re.finditer(rf"\bq{q_num}\s*[:=]\s*([^;.)]+)", block.group(1), re.I):
            hits.append(m.group(1).strip().lower())
    return hits


def _rotating_quarter_categories(
    db: dict[str, list[dict[str, str]]],
    card_lower: str,
    as_of: datetime.date | None,
) -> str:
    """Return lowercased rotating category text active for card_lower on as_of date."""
    if as_of is None:
        return ""
    q_num = ((as_of.month - 1) // 3) + 1
    year = as_of.year
    texts: list[str] = []
    for c in db.get("cards", []):
        name = (c.get("Card Name") or "").lower().strip()
        is_target = name == card_lower
        # Chase Freedom (Legacy) mirrors Freedom Flex's quarterly categories; consult Flex
        # so historical quarters still resolve even after Legacy's cell drops past quarters.
        is_flex_mirror = (
            "freedom" in card_lower
            and "flex" not in card_lower
            and "freedom flex" in name
        )
        if is_target or is_flex_mirror:
            for field in ("Merchant-Specific Bonuses", "Bonus Categories & Multipliers", "Notes"):
                val = c.get(field) or ""
                if val:
                    texts.append(val)
    segments: list[str] = []
    for t in texts:
        segments.extend(_extract_quarter_segments(t, year, q_num))
    return "; ".join(segments)


def _category_in_rotating(cat: str, rotating: str) -> bool:
    """Return True if a matched category overlaps the card's active rotating categories."""
    if not cat or not rotating:
        return False
    checks = (
        (("dining", "restaurant", "starbucks"), r"dining|restaurant"),
        (("grocer", "supermarket", "trader joe", "gelson"), r"grocer"),
        (("streaming", "netflix", "disney", "hulu"), r"streaming"),
        (("gas", "ev charging", "chevron", "shell", "mobil"), r"\b(?:gas|ev)\b"),
        (("home improvement", "home depot", "lowe"), r"home\s+improvement"),
        (("walmart",), r"walmart"),
        (("costco", "sam's club", "wholesale"), r"wholesale"),
        (("drugstore", "pharmac", "cvs", "walgreens"), r"drug"),
        (("department", "dept store"), r"dep(?:t|artment)"),
        (("utilities",), r"utilit"),
        (("entertainment",), r"entertainment"),
        (("transit", "transportation"), r"transit|transport"),
    )
    for cat_keys, rot_pattern in checks:
        if any(k in cat for k in cat_keys) and re.search(rot_pattern, rotating):
            return True
    return False


def estimate_used_rate_pct(
    db: dict[str, list[dict[str, str]]],
    card_used: str,
    rec: dict[str, str],
    as_of: datetime.date | None = None,
) -> float:
    """Estimate earn rate (%) of card_used for the matched category/merchant."""
    if _card_matches_field(card_used, rec.get("bestCard", "")):
        best_pct = parse_rate_pct(rec.get("rate", ""))
        if best_pct is not None:
            return best_pct

    if _card_matches_field(card_used, rec.get("backupCard", "")):
        backup_pct = parse_rate_pct(rec.get("backupRate", "")) or parse_rate_pct(rec.get("backupCard", ""))
        if backup_pct is not None:
            return backup_pct

    cat = (rec.get("category") or "").lower()
    card_lower = (card_used or "").lower().strip()
    card_row = next(
        (c for c in db.get("cards", []) if (c.get("Card Name") or "").lower().strip() == card_lower),
        None,
    )
    bonus_text = (card_row.get("Bonus Categories & Multipliers") or "").lower() if card_row else ""
    merchant_text = (card_row.get("Merchant-Specific Bonuses") or "").lower() if card_row else ""

    # Quarter-aware rotating category earn rates (Freedom Legacy, Freedom Flex, Discover It)
    rotating = _rotating_quarter_categories(db, card_lower, as_of)
    in_rotating = _category_in_rotating(cat, rotating)
    if "freedom" in card_lower and "flex" not in card_lower and in_rotating:
        return 5.0
    if "freedom flex" in card_lower and in_rotating:
        if any(k in cat for k in ("dining", "restaurant", "starbucks")):
            return 7.0
        return 5.0
    if "discover" in card_lower and in_rotating:
        return 5.0

    # Category-specific earn rates for cards in the household portfolio
    if any(k in cat for k in ("dining", "restaurant", "starbucks")):
        if "freedom flex" in card_lower:
            return 7.0 if (as_of is None and "7%" in (bonus_text + merchant_text)) else 3.0
        if "discover" in card_lower and as_of is None and "restaurant" in (bonus_text + merchant_text):
            return 5.0
        if "sapphire preferred" in card_lower or "sam's club" in card_lower:
            return 3.0
        if "amazon prime" in card_lower:
            return 2.0
    elif any(k in cat for k in ("grocer", "supermarket", "trader joe")):
        if "aaa daily" in card_lower:
            return 5.0
        if "freedom" in card_lower and as_of is None and "q4" in merchant_text and "grocery" in merchant_text:
            return 5.0
        if "blue cash everyday" in card_lower:
            return 3.0
        if "bofa custom cash" in card_lower:
            return 2.0
    elif any(k in cat for k in ("gas", "ev charging", "chevron", "shell", "mobil")):
        if "sam's club" in card_lower:
            return 5.0
        if "aaa daily" in card_lower or "blue cash everyday" in card_lower or "sapphire preferred" in card_lower:
            return 3.0
        if "amazon prime" in card_lower:
            return 2.0
    elif any(k in cat for k in ("drugstore", "pharmac", "cvs", "walgreens")):
        if "freedom flex" in card_lower or "aaa daily" in card_lower:
            return 3.0
        if "amazon prime" in card_lower:
            return 2.0
    elif any(k in cat for k in ("costco", "sam's club", "wholesale")):
        if "aaa daily" in card_lower:
            return 3.0
        if "sam's club" in card_lower and "sam's club" in cat:
            return 3.0
        if "bofa custom cash" in card_lower:
            return 2.0
    elif any(k in cat for k in ("streaming", "netflix", "disney", "hulu")):
        if "sapphire preferred" in card_lower or "aaa daily" in card_lower:
            return 3.0
    elif any(k in cat for k in ("amazon", "whole foods")):
        if "amazon prime" in card_lower:
            return 5.0
        if "blue cash everyday" in card_lower and "amazon.com" in cat:
            return 3.0
    elif "walmart" in cat:
        if "onepay" in card_lower:
            return 5.0
    elif any(k in cat for k in ("vacation rental", "airbnb", "vrbo")):
        if "sapphire preferred" in card_lower:
            return 3.0
    elif "utilities" in cat or "entertainment" in cat:
        if (
            "discover" in card_lower
            and as_of is None
            and ("utilities" in (bonus_text + merchant_text) or "entertainment" in (bonus_text + merchant_text))
        ):
            return 5.0

    # Fall back to card's Base Earn Rate
    if card_row:
        base_pct = parse_rate_pct(card_row.get("Base Earn Rate", ""))
        if base_pct is not None:
            return base_pct
    if "unlimited" in card_lower:
        return 1.5
    return 1.0


def _card_matches_field(card_used: str, field_value: str) -> bool:
    used = (card_used or "").lower().strip()
    fld = (field_value or "").lower().strip()
    if not used or not fld:
        return False
    return used == fld or used in fld


def _match_offer_credits(txns: list[dict[str, Any]]) -> dict[str, tuple[float, str]]:
    """Map debit txn IDs to matching targeted offer credits (1-to-1 by closest date/name)."""
    debits = []
    credits = []
    for t in txns:
        try:
            amt = float(t.get("amount", 0))
        except (TypeError, ValueError):
            continue
        ts = t.get("transacted_at") or t.get("posted") or 0
        dt = datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).date()
        desc = f"{t.get('payee') or ''} {t.get('description') or ''}".lower()
        if amt < 0:
            debits.append((t, abs(amt), dt, desc))
        elif amt > 0 and ("offer:" in desc or "rebate" in desc):
            credits.append((t, amt, dt, desc))

    matched: dict[str, tuple[float, str]] = {}
    for _, c_amt, c_date, c_desc in credits:
        c_tokens = [
            tok
            for tok in re.split(r"[^a-z0-9]+", c_desc.replace("offer:", " "))
            if len(tok) >= 4 and tok not in {"offer", "credit", "rebate", "chase", "amex"}
        ]
        if not c_tokens:
            continue
        candidates = []
        for d_txn, d_amt, d_date, d_desc in debits:
            d_id = str(d_txn.get("id") or "")
            if d_id in matched:
                continue
            day_diff = abs((c_date - d_date).days)
            if day_diff > 5:
                continue
            if any(tok in d_desc for tok in c_tokens):
                # Prefer closest date and larger matching charge
                candidates.append((day_diff, -d_amt, d_id))
        if candidates:
            candidates.sort()
            best_id = candidates[0][2]
            matched[best_id] = (c_amt, c_desc.strip())
    return matched


def audit_accounts(
    simplefin_payload: dict[str, Any],
    db: dict[str, list[dict[str, str]]],
    clues: list[dict],
    custom_map: dict[str, str] | None = None,
    include_pending: bool = False,
    audited_at: str | None = None,
) -> list[dict[str, str]]:
    """Audit all mapped credit card transactions and return structured rows."""
    custom_map = custom_map or {}
    known_cards = {c.get("Card Name", "").lower().strip() for c in db.get("cards", [])}
    stamp = audited_at or datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    findings: list[dict[str, str]] = []

    for acc in simplefin_payload.get("accounts", []):
        card_used = map_account_to_card(acc, custom_map)
        if not card_used:
            continue
        cardholder = find_cardholder(db, card_used) or "Unknown"
        txns = acc.get("transactions") or []
        offer_matches = _match_offer_credits(txns)

        for t in txns:
            if t.get("pending") and not include_pending:
                continue
            try:
                amount = float(t.get("amount", 0))
            except (TypeError, ValueError):
                continue
            if amount >= 0:
                # Positive amounts are payments, refunds, or statement credits
                continue

            payee = str(t.get("payee") or "")
            desc = str(t.get("description") or "")
            combined_lower = f"{payee} {desc}".lower()
            if any(k in combined_lower for k in SKIP_TXN_KEYWORDS):
                continue

            ts = t.get("transacted_at") or t.get("posted") or 0
            tx_date = datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).date()
            merchant = clean_merchant_text(payee, desc)
            rec = recommend_for_merchant(db, clues, payee, desc, as_of=tx_date)

            offer_hit = offer_matches.get(str(t.get("id") or ""))
            best_pct = parse_rate_pct(rec["rate"])
            used_pct = estimate_used_rate_pct(db, card_used, rec, as_of=tx_date)
            missed_dollars = 0.0
            rate_summary = ""
            if best_pct is not None and best_pct > used_pct:
                missed_dollars = abs(amount) * (best_pct - used_pct) / 100.0
                rate_summary = f" (est. {used_pct:g}% vs {best_pct:g}%)"

            if _card_matches_field(card_used, rec["bestCard"]):
                status = "OK"
                missed_dollars = 0.0
                note = f"Matched {rec['source']}."
            elif offer_hit:
                credit_amt, offer_desc = offer_hit
                status = "OK (Offer)"
                missed_dollars = 0.0
                note = f"Targeted offer credit detected (+${credit_amt:.2f}: {offer_desc}); normal pick is {rec['bestCard']}."
            elif best_pct is not None and (used_pct >= best_pct or missed_dollars < 0.005):
                status = "OK (Tie)"
                missed_dollars = 0.0
                pref_best = get_card_preference(db, rec["bestCard"])
                pref_used = get_card_preference(db, card_used)
                pref_note = (
                    f" (preferred card is {rec['bestCard']}, Pref #{pref_best:g})"
                    if pref_best < pref_used
                    else ""
                )
                note = f"Same earn rate ({used_pct:g}% vs {best_pct:g}%); no missed cash back{pref_note}."
            elif _card_matches_field(card_used, rec["backupCard"]):
                status = "Backup OK"
                note = f"Used #2/backup card; #1 is {rec['bestCard']} ({rec['rate']}){rate_summary}."
            elif card_used.lower().strip() not in known_cards:
                status = "Review"
                note = f"'{card_used}' is not in Cards tab yet; recommended {rec['bestCard']} ({rec['rate']}){rate_summary}."
            elif best_pct is None:
                status = "Review"
                missed_dollars = 0.0
                note = f"Unable to verify earn rate difference against {rec['bestCard']} ({rec['rate'] or 'no rate specified'}); review manually."
            elif rec["source"] == "Catch-All Default":
                status = "Review"
                note = f"Uncategorized merchant — if general spend, use {rec['bestCard']} ({rec['rate']}){rate_summary}; add to Merchant_Overrides if bonus category."
            else:
                status = "Wrong Card"
                note = f"{rec['source']} ({rec['category']}): use {rec['bestCard']} ({rec['rate']}) instead of {card_used}{rate_summary}."

            findings.append(
                {
                    "Date": tx_date.isoformat(),
                    "Amount": f"${abs(amount):.2f}",
                    "Merchant": merchant,
                    "Matched Category": rec["category"],
                    "Card Used": card_used,
                    "Cardholder": cardholder,
                    "Recommended Card": rec["bestCard"],
                    "Recommended Rate": rec["rate"],
                    "Status": status,
                    "Missed Cash Back": f"${missed_dollars:.2f}",
                    "Notes": note,
                    "Audited At": stamp,
                }
            )

    # Sort newest date first, then Wrong Card before Backup/OK/Dismissed on the same date
    status_rank = {"Wrong Card": 0, "Review": 1, "Backup OK": 2, "OK (Offer)": 3, "OK (Tie)": 3, "OK": 4, "Dismissed": 5}
    findings.sort(
        key=lambda r: (r["Date"], -status_rank.get(r["Status"], 9)),
        reverse=True,
    )
    return findings


def build_gsheets_batch(findings: list[dict[str, str]]) -> list[dict[str, Any]]:
    rows = [AUDIT_HEADERS] + [[r[h] for h in AUDIT_HEADERS] for r in findings]
    return [
        {"op": "clear", "range": "Audit_Findings!A2:L500"},
        {"op": "write", "range": "Audit_Findings!A1", "data": rows},
    ]


def write_findings_to_sheet(
    findings: list[dict[str, str]],
    spreadsheet_id: str,
    batch_file: pathlib.Path,
) -> None:
    batch = build_gsheets_batch(findings)
    batch_file.parent.mkdir(parents=True, exist_ok=True)
    batch_file.write_text(json.dumps(batch, indent=2), encoding="utf-8")

    gsheets_bin = shutil.which("gsheets")
    if not gsheets_bin:
        raise RuntimeError(
            f"'gsheets' CLI not found on PATH. Batch JSON was written to {batch_file}; "
            "run from Antigravity or install gsheets CLI to sync automatically."
        )
    proc = subprocess.run(
        [gsheets_bin, "mutate", "batch", spreadsheet_id, "-f", str(batch_file)],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"gsheets mutate batch failed (exit {proc.returncode}):\n{proc.stdout}\n{proc.stderr}"
        )
    print(proc.stdout.strip())


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Audit SimpleFIN transactions against Which Card? rules."
    )
    parser.add_argument("--days", type=int, default=14, help="Lookback window in days (default: 14)")
    parser.add_argument(
        "--secret-file",
        type=pathlib.Path,
        default=DEFAULT_SECRET_PATH,
        help=f"SimpleFIN Access URL file (default: {DEFAULT_SECRET_PATH})",
    )
    parser.add_argument(
        "--snapshot",
        type=pathlib.Path,
        help="Read saved SimpleFIN JSON snapshot instead of calling the live API",
    )
    parser.add_argument(
        "--save-snapshot",
        type=pathlib.Path,
        help="Optional path to save the fetched SimpleFIN JSON response",
    )
    parser.add_argument(
        "--offline-rules",
        action="store_true",
        help="Use FALLBACK_DB from index.html instead of fetching live CSVs",
    )
    parser.add_argument(
        "--include-pending",
        action="store_true",
        help="Include pending transactions in audit",
    )
    parser.add_argument(
        "--write-sheet",
        action="store_true",
        help="Sync results to the Audit_Findings tab using gsheets CLI",
    )
    parser.add_argument(
        "--spreadsheet-id",
        default=DEFAULT_SPREADSHEET_ID,
        help="Target Google Spreadsheet ID",
    )
    parser.add_argument(
        "--batch-out",
        type=pathlib.Path,
        default=pathlib.Path.home() / ".bestcard" / "audit_batch.json",
        help="Path to write gsheets batch JSON",
    )
    parser.add_argument(
        "--csv-out",
        type=pathlib.Path,
        help="Optional local CSV path for audit output",
    )
    args = parser.parse_args()

    if args.snapshot:
        payload = json.loads(args.snapshot.read_text(encoding="utf-8"))
    else:
        access_url = os.environ.get("SIMPLEFIN_ACCESS_URL", "").strip()
        if not access_url and args.secret_file.is_file():
            access_url = args.secret_file.read_text(encoding="utf-8").strip()
        if not access_url:
            raise SystemExit(
                f"SimpleFIN Access URL not found. Set SIMPLEFIN_ACCESS_URL or run scripts/claim_simplefin.py first."
            )
        payload = fetch_simplefin_accounts(access_url, days=args.days)
        if args.save_snapshot:
            args.save_snapshot.parent.mkdir(parents=True, exist_ok=True)
            args.save_snapshot.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    db, clues = load_rules_db(offline=args.offline_rules)
    custom_map = load_account_map()
    findings = audit_accounts(
        payload,
        db,
        clues,
        custom_map=custom_map,
        include_pending=args.include_pending,
    )

    counts: dict[str, int] = {}
    for row in findings:
        counts[row["Status"]] = counts.get(row["Status"], 0) + 1
    print(f"Audited {len(findings)} posted credit card charges: {counts}")
    for row in findings:
        if row["Status"] != "OK":
            print(
                f"  [{row['Status']}] {row['Date']} {row['Amount']:>8} (missed {row['Missed Cash Back']}) | "
                f"{row['Merchant']:<26} | Used: {row['Card Used']} -> Best: {row['Recommended Card']} ({row['Recommended Rate']})"
            )

    if args.csv_out:
        args.csv_out.parent.mkdir(parents=True, exist_ok=True)
        with args.csv_out.open("w", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, fieldnames=AUDIT_HEADERS)
            w.writeheader()
            w.writerows(findings)
        print(f"Wrote CSV report to {args.csv_out}")

    if args.write_sheet:
        write_findings_to_sheet(findings, args.spreadsheet_id, args.batch_out)
    else:
        batch = build_gsheets_batch(findings)
        args.batch_out.parent.mkdir(parents=True, exist_ok=True)
        args.batch_out.write_text(json.dumps(batch, indent=2), encoding="utf-8")
        print(f"Prepared gsheets batch file at {args.batch_out}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
