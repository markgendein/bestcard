"""Scheduled card-benefits & quarterly-category research agent for Which Card?.

Phase 1: Fetches curated official issuer pages directly (HTML -> plain text, capped).
Phase 2: Calls Gemini REST API with Google Search grounding to detect changed
         benefits, earn rates, caps, credits, promos, and rotating quarterly categories.
Phase 3: Deterministically verifies source domains against OFFICIAL_ISSUER_DOMAINS,
         downgrading unverified/third-party claims to "Non-Issuer" with an explicit
         Source Note, validates Target Tab/Key/Field against the live Google Sheet,
         deduplicates against Pending/Applied/Rejected Update IDs, marks replaced
         Pending rows as Superseded, and appends ONLY new Pending proposals to
         `Proposed_Updates`.

NEVER writes directly to `Cards`, `Category_Rules`, or `Merchant_Overrides`.
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import html.parser
import json
import os
import pathlib
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import audit_transactions as audit  # noqa: E402
import http_retry  # noqa: E402
import sheets_client as sc  # noqa: E402

PROPOSED_UPDATES_SHEET = "Proposed_Updates"
PROPOSED_UPDATE_HEADERS = [
    "Update ID",
    "Detected At",
    "Change Type",
    "Target Tab",
    "Target Key",
    "Field",
    "Current Value",
    "Proposed Value",
    "Effective Window",
    "Summary / Rationale",
    "Source Authority",
    "Source Name",
    "Source URLs",
    "Source Note",
    "Status",
    "Decided At",
    "Decided By",
]

ALLOWED_TARGET_TABS = ("Cards", "Category_Rules", "Merchant_Overrides")
PRIMARY_KEY_BY_TAB = {
    "Cards": "Card Name",
    "Category_Rules": "Category",
    "Merchant_Overrides": "Merchant Name",
}

ISSUER_FETCH_TIMEOUT_SECONDS = 20.0
MAX_ISSUER_TEXT_BYTES = 12_000
DEFAULT_GEMINI_MODELS = ("gemini-3.1-flash-lite", "gemini-flash-lite-latest", "gemini-flash-latest")

OFFICIAL_ISSUER_DOMAINS: dict[str, tuple[str, ...]] = {
    "AAA Daily Advantage": ("aaa.com", "breadfinancial.com", "comenity.net"),
    "Amazon Prime Visa": ("chase.com", "amazon.com"),
    "Amex Blue Cash Everyday": ("americanexpress.com",),
    "Chase Freedom Flex": ("chase.com", "chasebonus.com"),
    "Chase Freedom (Legacy)": ("chase.com", "chasebonus.com"),
    "Chase Sapphire Preferred": ("chase.com",),
    "BofA Custom Cash": ("bankofamerica.com",),
    "Citi Custom Cash": ("citi.com",),
    "Citi Double Cash": ("citi.com",),
    "Discover It": ("discover.com",),
    "Fidelity Rewards Visa Signature": ("fidelity.com", "myaccountaccess.com", "elanfinancialservices.com"),
    "Sam's Club Mastercard": ("samsclub.com", "synchrony.com"),
    "OnePay CashRewards Card": ("onepay.com", "one.app", "walmart.com", "synchrony.com"),
}

ALL_OFFICIAL_DOMAINS: tuple[str, ...] = tuple(
    sorted({d for domains in OFFICIAL_ISSUER_DOMAINS.values() for d in domains})
)

ISSUER_SOURCES: dict[str, list[str]] = {
    "AAA Daily Advantage": [
        "https://finance.aaa.com/credit-card",
    ],
    "Amazon Prime Visa": [
        "https://creditcards.chase.com/cash-back-credit-cards/prime-visa",
    ],
    "Amex Blue Cash Everyday": [
        "https://www.americanexpress.com/us/credit-cards/card/blue-cash-everyday/",
    ],
    "Chase Freedom Flex": [
        "https://creditcards.chase.com/cash-back-credit-cards/freedom/flex",
        "https://www.chasebonus.com/",
    ],
    "Chase Freedom (Legacy)": [
        "https://www.chasebonus.com/",
    ],
    "Chase Sapphire Preferred": [
        "https://creditcards.chase.com/rewards-credit-cards/sapphire/preferred",
    ],
    "BofA Custom Cash": [
        "https://www.bankofamerica.com/credit-cards/products/cash-back-credit-card/",
    ],
    "Citi Custom Cash": [
        "https://www.citi.com/credit-cards/citi-custom-cash-credit-card",
    ],
    "Citi Double Cash": [
        "https://www.citi.com/credit-cards/citi-double-cash-credit-card",
    ],
    "Discover It": [
        "https://www.discover.com/credit-cards/cash-back/cashback-calendar.html",
        "https://www.discover.com/credit-cards/cash-back/it-card.html",
    ],
    "Fidelity Rewards Visa Signature": [
        "https://www.fidelity.com/spend-save/visa-signature-card",
    ],
    "Sam's Club Mastercard": [
        "https://www.samsclub.com/content/credit",
    ],
    "OnePay CashRewards Card": [
        "https://www.onepay.com/",
    ],
}

REDIRECT_HOST_SUBSTRINGS = (
    "vertexaisearch.cloud.google.com",
    "google.com/url",
)


class _TextExtractor(html.parser.HTMLParser):
    _SKIP_TAGS = {"script", "style", "noscript", "svg", "head"}

    def __init__(self) -> None:
        super().__init__()
        self._skip_depth = 0
        self.chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() in self._SKIP_TAGS:
            self._skip_depth += 1

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in self._SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            cleaned = data.strip()
            if cleaned:
                self.chunks.append(cleaned)


def html_to_text(raw_html: str, max_bytes: int = MAX_ISSUER_TEXT_BYTES) -> str:
    parser = _TextExtractor()
    try:
        parser.feed(raw_html)
    except Exception:
        return re.sub(r"<[^>]+>", " ", raw_html)[:max_bytes]
    joined = re.sub(r"\s+", " ", " ".join(parser.chunks)).strip()
    return joined[:max_bytes]


def extract_domain(url: str) -> str:
    try:
        parsed = urllib.parse.urlsplit((url or "").strip())
    except ValueError:
        return ""
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return ""
    return parsed.hostname.lower().removeprefix("www.")


def is_safe_http_url(url: str) -> bool:
    try:
        parsed = urllib.parse.urlsplit((url or "").strip())
    except ValueError:
        return False
    return parsed.scheme in ("http", "https") and bool(parsed.hostname)


def is_redirect_wrapper_url(url: str) -> bool:
    lower = (url or "").lower()
    return any(marker in lower for marker in REDIRECT_HOST_SUBSTRINGS)


def domain_matches_allowlist(domain: str, allowlist: tuple[str, ...]) -> bool:
    if not domain:
        return False
    return any(domain == allowed or domain.endswith(f".{allowed}") for allowed in allowlist)


def get_allowed_domains_for_target(target_tab: str, target_key: str) -> tuple[str, ...]:
    if target_tab == "Cards" and target_key in OFFICIAL_ISSUER_DOMAINS:
        return OFFICIAL_ISSUER_DOMAINS[target_key]
    return ALL_OFFICIAL_DOMAINS


def classify_source_authority(
    source_urls: list[str],
    target_tab: str,
    target_key: str,
    readable_official_urls: set[str] | None = None,
    claimed_source_note: str = "",
) -> tuple[str, str]:
    """Deterministically verify source authority against OFFICIAL_ISSUER_DOMAINS.

    Marks "Official Issuer" ONLY when at least one non-redirect URL matches the
    card/issuer's official domain allowlist (or was directly fetched and readable
    from an official issuer page). Otherwise returns "Non-Issuer" with an
    explicit note naming the third-party domains.
    """
    allowed = get_allowed_domains_for_target(target_tab, target_key)
    readable = readable_official_urls or set()
    official_hits: list[str] = []
    third_party_domains: list[str] = []

    for url in source_urls:
        if not is_safe_http_url(url):
            continue
        dom = extract_domain(url)
        if not dom:
            continue
        if is_redirect_wrapper_url(url):
            third_party_domains.append("search-redirect")
            continue
        if domain_matches_allowlist(dom, allowed):
            official_hits.append(dom)
        elif dom not in third_party_domains:
            third_party_domains.append(dom)

    # Also treat a directly fetched & readable official URL whose domain matches as verified
    if official_hits:
        dedup_hits = list(dict.fromkeys(official_hits))
        note = claimed_source_note.strip()
        if any(extract_domain(u) in dedup_hits for u in readable):
            return "Official Issuer", note or f"Verified directly from official issuer domain ({', '.join(dedup_hits)})."
        return "Official Issuer", note or f"Linked to official issuer domain ({', '.join(dedup_hits)})."

    if third_party_domains:
        dom_list = ", ".join(dict.fromkeys(third_party_domains))
        base = f"Not from official issuer (cited: {dom_list}). Verify terms on the issuer's website before accepting."
        if claimed_source_note.strip():
            return "Non-Issuer", f"{base} {claimed_source_note.strip()}"
        return "Non-Issuer", base

    base = "Official issuer page could not be verified directly. Verify before accepting."
    if claimed_source_note.strip():
        return "Non-Issuer", f"{base} {claimed_source_note.strip()}"
    return "Non-Issuer", base


def make_update_id(target_tab: str, target_key: str, field: str, proposed_value: str) -> str:
    canonical = "|".join([
        target_tab.strip().lower(),
        target_key.strip().lower(),
        field.strip().lower(),
        re.sub(r"\s+", " ", proposed_value.strip()),
    ])
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]
    return f"upd-{digest}"


def compute_quarter_context(today: datetime.date) -> dict[str, str]:
    q = ((today.month - 1) // 3) + 1
    next_q = 1 if q == 4 else q + 1
    next_yr = today.year + 1 if q == 4 else today.year
    return {
        "today": today.isoformat(),
        "current_quarter": f"Q{q} {today.year}",
        "next_quarter": f"Q{next_q} {next_yr}",
    }


def fetch_issuer_pages(
    card_filter: set[str] | None = None,
    *,
    opener: Any | None = None,
) -> tuple[dict[str, list[dict[str, Any]]], set[str]]:
    """Fetch curated official issuer pages and record per-URL readability."""
    results: dict[str, list[dict[str, Any]]] = {}
    readable_urls: set[str] = set()
    ok_count = 0
    fail_count = 0

    for card_name, urls in ISSUER_SOURCES.items():
        if card_filter and card_name.lower() not in card_filter:
            continue
        card_entries: list[dict[str, Any]] = []
        for url in urls:
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": "Mozilla/5.0 (compatible; BestCardUpdatesBot/1.0)",
                    "Accept": "text/html,application/xhtml+xml",
                },
            )
            try:
                status, raw_bytes = http_retry.urlopen_with_retry(
                    req,
                    service="issuer",
                    operation=f"GET {extract_domain(url)}",
                    timeout=ISSUER_FETCH_TIMEOUT_SECONDS,
                    max_retries=1,
                    backoff_seconds=(2.0,),
                    opener=opener,
                )
                text = html_to_text(raw_bytes.decode("utf-8", errors="replace"))
                readable = 200 <= status < 300 and len(text) >= 120
                if readable:
                    readable_urls.add(url)
                    ok_count += 1
                else:
                    fail_count += 1
                card_entries.append({
                    "url": url,
                    "status": status,
                    "readable": readable,
                    "snippet": text[:MAX_ISSUER_TEXT_BYTES] if readable else "",
                })
            except Exception as exc:
                fail_count += 1
                card_entries.append({
                    "url": url,
                    "status": type(exc).__name__,
                    "readable": False,
                    "snippet": "",
                })
        results[card_name] = card_entries

    print(
        f"[updates] issuer_fetch_ok={ok_count} issuer_fetch_fail={fail_count}",
        flush=True,
    )
    return results, readable_urls


def strip_json_fences(raw_text: str) -> str:
    text = (raw_text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.I)
        text = re.sub(r"\s*```$", "", text)
    # Fallback: extract outermost JSON object or array
    if not text.startswith(("{", "[")):
        match = re.search(r"(\[[\s\S]*\]|\{[\s\S]*\})", text)
        if match:
            text = match.group(1)
    return text.strip()


def extract_grounding_urls(response_body: dict[str, Any]) -> list[str]:
    urls: list[str] = []
    candidates = response_body.get("candidates") or []
    for cand in candidates:
        gm = cand.get("groundingMetadata") or {}
        for chunk in gm.get("groundingChunks") or []:
            web = chunk.get("web") or {}
            uri = str(web.get("uri") or "").strip()
            if uri and is_safe_http_url(uri) and uri not in urls:
                urls.append(uri)
    return urls


def call_gemini_research(
    db: dict[str, list[dict[str, str]]],
    issuer_pages: dict[str, list[dict[str, Any]]],
    api_key: str,
    today: datetime.date,
    *,
    models: tuple[str, ...] = DEFAULT_GEMINI_MODELS,
    card_filter: set[str] | None = None,
    opener: Any | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Ask Gemini with Google Search grounding to identify factual card changes."""
    qctx = compute_quarter_context(today)
    cards_for_prompt = [
        c for c in db["cards"]
        if not card_filter or (c.get("Card Name") or "").lower() in card_filter
    ]
    prompt = (
        "You are verifying a household's credit card rewards spreadsheet against "
        "authoritative issuer terms and current rotating quarterly categories.\n"
        f"Today: {qctx['today']} (Current quarter: {qctx['current_quarter']}, "
        f"Next quarter: {qctx['next_quarter']}).\n\n"
        "RULES:\n"
        "1. Prioritize official card issuer websites (e.g., chase.com, discover.com, "
        "citi.com, americanexpress.com, bankofamerica.com, fidelity.com, samsclub.com, "
        "onepay.com, breadfinancial.com/aaa.com). Use Google Search if an issuer page "
        "below is blank/blocked or to verify announcements.\n"
        "2. Propose ONLY factual changes where the live spreadsheet value is outdated, "
        "missing a newly announced quarterly category, or has an expired/changed benefit, "
        "annual fee, cap, credit, or rate.\n"
        "3. Every proposal MUST reference an exact existing Target Tab ('Cards', "
        "'Category_Rules', or 'Merchant_Overrides'), exact existing Target Key "
        "(Card Name / Category / Merchant Name), and exact existing column header Field.\n"
        "4. Include the exact direct source URL(s) in source_urls (prefer issuer URLs, "
        "not search redirect links).\n"
        "5. Do NOT propose expiring, removing, or replacing any promo/rate whose end date "
        "is on or after Today (e.g., an intro rate valid through Jan 31, 2027 is still active "
        "on Jan 1, 2027 — leave it in place until after its end date).\n"
        "6. Do NOT drop valid ongoing `#2 Best Card` backup options when cleaning up expired "
        "quarterly text.\n"
        "7. Keep `#1 Best Card` values as canonical card names from `Cards` (put quarter "
        "windows like `5% (Q1 2027)` in `#1 Earn Rate` / notes rather than inventing "
        "non-canonical card names).\n"
        "8. Return ONLY a JSON array (no markdown prose). Return [] if everything is accurate.\n\n"
        "Each JSON object MUST have keys:\n"
        '  "change_type": "Quarterly Category" | "Earn Rate" | "Benefit / Credit" | "Cap / Fee" | "Promo Expiry",\n'
        '  "target_tab": "Cards" | "Category_Rules" | "Merchant_Overrides",\n'
        '  "target_key": "<exact primary key value>",\n'
        '  "field": "<exact existing column header>",\n'
        '  "proposed_value": "<complete replacement text for that single cell>",\n'
        '  "effective_window": "<e.g., Q1 2027 (Jan 1 - Mar 31, 2027) or Ongoing>",\n'
        '  "summary": "<concise rationale for Mark & Yael>",\n'
        '  "source_name": "<e.g., Chase Freedom Flex or Doctor of Credit>",\n'
        '  "source_urls": ["https://..."],\n'
        '  "source_note": "<optional note if source is non-issuer or partial>"\n\n'
        f"CURRENT CARDS:\n{json.dumps(cards_for_prompt, ensure_ascii=False)}\n\n"
        f"CURRENT CATEGORY_RULES:\n{json.dumps(db['categoryRules'], ensure_ascii=False)}\n\n"
        f"CURRENT MERCHANT_OVERRIDES:\n{json.dumps(db['merchantOverrides'], ensure_ascii=False)}\n\n"
        f"FETCHED OFFICIAL ISSUER PAGES:\n{json.dumps(issuer_pages, ensure_ascii=False)}\n"
    )

    last_error: Exception | None = None
    for model in models:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
        payload = {
            "contents": [{"parts": [{"text": prompt}]}],
            "tools": [{"google_search": {}}],
            "generationConfig": {"temperature": 0.1},
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json", "User-Agent": "BestCardUpdates/1.0"},
        )
        try:
            _, raw_bytes = http_retry.urlopen_with_retry(
                req,
                service="gemini",
                operation=f"POST models/{model}:generateContent (grounded)",
                timeout=45.0,
                max_retries=1,
                opener=opener,
            )
            body = json.loads(raw_bytes.decode("utf-8"))
            parts = body["candidates"][0]["content"]["parts"]
            text = "".join(str(p.get("text", "")) for p in parts)
            parsed = json.loads(strip_json_fences(text))
            grounding_urls = extract_grounding_urls(body)
            if isinstance(parsed, dict) and isinstance(parsed.get("proposals"), list):
                parsed = parsed["proposals"]
            if not isinstance(parsed, list):
                raise ValueError("Gemini output was not a JSON array.")
            return parsed, grounding_urls
        except Exception as exc:
            last_error = exc
            detail = ""
            if isinstance(exc, urllib.error.HTTPError):
                try:
                    detail = f" body={exc.read().decode('utf-8', errors='replace')[:240]!r}"
                except Exception:
                    detail = ""
            print(f"[updates] Warning: model {model} failed ({exc}){detail}; trying fallback.", file=sys.stderr, flush=True)

    raise RuntimeError(f"All Gemini research models failed: {last_error}")


def validate_and_build_proposals(
    raw_proposals: list[dict[str, Any]],
    tab_matrices: dict[str, list[list[str]]],
    existing_updates: list[dict[str, str]],
    *,
    detected_at: str,
    readable_official_urls: set[str] | None = None,
    grounding_urls: list[str] | None = None,
) -> tuple[list[list[str]], list[int], dict[str, int]]:
    """Validate raw proposals against sheet schema, verify source authority, dedupe & supersede."""
    headers_by_tab: dict[str, list[str]] = {}
    rows_by_tab_and_key: dict[str, dict[str, dict[str, str]]] = {}

    for tab in ALLOWED_TARGET_TABS:
        matrix = tab_matrices.get(tab) or []
        if not matrix:
            headers_by_tab[tab] = []
            rows_by_tab_and_key[tab] = {}
            continue
        headers = [str(h).strip() for h in matrix[0]]
        headers_by_tab[tab] = headers
        pk = PRIMARY_KEY_BY_TAB[tab]
        by_key: dict[str, dict[str, str]] = {}
        for d in sc.matrix_to_dicts(matrix):
            key_val = (d.get(pk) or "").strip()
            if key_val:
                by_key[key_val.lower()] = d
        rows_by_tab_and_key[tab] = by_key

    # Track existing Update IDs across ALL statuses (so Rejected/Applied are never re-proposed)
    known_ids = {
        (u.get("Update ID") or "").strip()
        for u in existing_updates
        if (u.get("Update ID") or "").strip()
    }

    # Track existing Pending rows by (tab, key, field) -> list of 1-based sheet row numbers
    pending_by_slot: dict[tuple[str, str, str], list[tuple[int, str]]] = {}
    for idx, u in enumerate(existing_updates, start=2):
        if (u.get("Status") or "").strip().lower() == "pending":
            slot = (
                (u.get("Target Tab") or "").strip().lower(),
                (u.get("Target Key") or "").strip().lower(),
                (u.get("Field") or "").strip().lower(),
            )
            pending_by_slot.setdefault(slot, []).append((idx, (u.get("Update ID") or "").strip()))

    new_rows: list[list[str]] = []
    superseded_row_nums: set[int] = set()
    seen_new_ids: set[str] = set()
    stats = {
        "candidates": len(raw_proposals),
        "added": 0,
        "deduped": 0,
        "superseded": 0,
        "invalid": 0,
        "official": 0,
        "non_issuer": 0,
    }

    for item in raw_proposals:
        if not isinstance(item, dict):
            stats["invalid"] += 1
            continue
        target_tab = str(item.get("target_tab") or "").strip()
        target_key = str(item.get("target_key") or "").strip()
        field = str(item.get("field") or "").strip()
        proposed_value = str(item.get("proposed_value") or "").strip()
        if (
            target_tab not in ALLOWED_TARGET_TABS
            or not target_key
            or not field
            or not proposed_value
        ):
            stats["invalid"] += 1
            continue

        headers = headers_by_tab.get(target_tab, [])
        if field not in headers:
            stats["invalid"] += 1
            continue

        target_row = rows_by_tab_and_key.get(target_tab, {}).get(target_key.lower())
        if not target_row:
            stats["invalid"] += 1
            continue

        pk_header = PRIMARY_KEY_BY_TAB[target_tab]
        canonical_key = target_row[pk_header]
        current_value = str(target_row.get(field) or "").strip()
        if current_value == proposed_value:
            stats["invalid"] += 1
            continue

        update_id = make_update_id(target_tab, canonical_key, field, proposed_value)
        if update_id in known_ids or update_id in seen_new_ids:
            stats["deduped"] += 1
            continue

        raw_urls = item.get("source_urls") or []
        if isinstance(raw_urls, str):
            raw_urls = [u.strip() for u in re.split(r"[\n,;]+", raw_urls) if u.strip()]
        safe_urls = [u.strip() for u in raw_urls if is_safe_http_url(str(u))]
        if not safe_urls and grounding_urls:
            safe_urls = [u for u in grounding_urls if is_safe_http_url(u)][:3]

        authority, source_note = classify_source_authority(
            safe_urls,
            target_tab,
            canonical_key,
            readable_official_urls=readable_official_urls,
            claimed_source_note=str(item.get("source_note") or ""),
        )
        if authority == "Official Issuer":
            stats["official"] += 1
        else:
            stats["non_issuer"] += 1

        # Supersede any older Pending row targeting the same slot with a different value
        slot = (target_tab.lower(), canonical_key.lower(), field.lower())
        for old_row_num, old_id in pending_by_slot.get(slot, []):
            if old_id != update_id and old_row_num not in superseded_row_nums:
                superseded_row_nums.add(old_row_num)
                stats["superseded"] += 1

        source_name = str(item.get("source_name") or "").strip()
        if not source_name and safe_urls:
            source_name = extract_domain(safe_urls[0])

        new_rows.append([
            update_id,
            detected_at,
            str(item.get("change_type") or "Card Update").strip(),
            target_tab,
            canonical_key,
            field,
            current_value,
            proposed_value,
            str(item.get("effective_window") or "").strip(),
            str(item.get("summary") or "").strip(),
            authority,
            source_name,
            "\n".join(safe_urls),
            source_note,
            "Pending",
            "",
            "",
        ])
        seen_new_ids.add(update_id)
        stats["added"] += 1

    return new_rows, sorted(superseded_row_nums), stats


def build_proposed_updates_batch(
    new_rows: list[list[str]],
    superseded_row_nums: list[int],
    sheet_name: str = PROPOSED_UPDATES_SHEET,
) -> list[dict[str, Any]]:
    ops: list[dict[str, Any]] = []
    for row_num in superseded_row_nums:
        ops.append({
            "op": "write",
            "range": f"'{sheet_name}'!O{row_num}",
            "data": [["Superseded"]],
        })
    if new_rows:
        ops.append({
            "op": "append",
            "range": f"'{sheet_name}'!A1:Q1",
            "data": new_rows,
        })
    return ops


def run_card_update_check(
    client: Any,
    spreadsheet_id: str,
    gemini_api_key: str,
    *,
    today: datetime.date | None = None,
    card_filter: set[str] | None = None,
    dry_run: bool = False,
    skip_issuer_fetch: bool = False,
    raw_proposals_override: list[dict[str, Any]] | None = None,
    grounding_urls_override: list[str] | None = None,
    issuer_opener: Any | None = None,
    gemini_opener: Any | None = None,
) -> dict[str, Any]:
    ref_today = today or datetime.date.today()
    detected_at = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    tab_matrices = {
        "Cards": client.read_range(spreadsheet_id, "Cards!A1:Z200"),
        "Category_Rules": client.read_range(spreadsheet_id, "Category_Rules!A1:Z200"),
        "Merchant_Overrides": client.read_range(spreadsheet_id, "Merchant_Overrides!A1:Z500"),
    }
    try:
        existing_matrix = client.read_range(spreadsheet_id, f"'{PROPOSED_UPDATES_SHEET}'!A1:Q500")
    except Exception:
        existing_matrix = [PROPOSED_UPDATE_HEADERS]

    db = {
        "cards": [c for c in sc.matrix_to_dicts(tab_matrices["Cards"]) if c.get("Card Name")],
        "categoryRules": [r for r in sc.matrix_to_dicts(tab_matrices["Category_Rules"]) if r.get("Category")],
        "merchantOverrides": [m for m in sc.matrix_to_dicts(tab_matrices["Merchant_Overrides"]) if m.get("Merchant Name")],
    }
    if not db["cards"]:
        raise RuntimeError("Cards tab is empty; aborting card update check.")
    existing_updates = sc.matrix_to_dicts(existing_matrix)

    if skip_issuer_fetch or raw_proposals_override is not None:
        issuer_pages: dict[str, list[dict[str, Any]]] = {}
        readable_urls: set[str] = set()
    else:
        issuer_pages, readable_urls = fetch_issuer_pages(
            card_filter=card_filter,
            opener=issuer_opener,
        )

    if raw_proposals_override is not None:
        raw_proposals = raw_proposals_override
        grounding_urls = grounding_urls_override or []
    else:
        if not gemini_api_key:
            raise RuntimeError("GEMINI_API_KEY is required to run card update research.")
        raw_proposals, grounding_urls = call_gemini_research(
            db,
            issuer_pages,
            gemini_api_key,
            ref_today,
            card_filter=card_filter,
            opener=gemini_opener,
        )

    new_rows, superseded_row_nums, stats = validate_and_build_proposals(
        raw_proposals,
        tab_matrices,
        existing_updates,
        detected_at=detected_at,
        readable_official_urls=readable_urls,
        grounding_urls=grounding_urls,
    )

    ops = build_proposed_updates_batch(new_rows, superseded_row_nums)
    if ops and not dry_run:
        client.apply_batch(spreadsheet_id, ops)

    return {
        "dry_run": dry_run,
        "stats": stats,
        "new_rows": new_rows,
        "superseded_rows": superseded_row_nums,
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Check authoritative issuer sources and propose card benefit updates."
    )
    parser.add_argument(
        "--spreadsheet-id",
        default=os.environ.get("SPREADSHEET_ID", audit.DEFAULT_SPREADSHEET_ID),
    )
    parser.add_argument(
        "--cards",
        default="",
        help="Optional comma-separated card names to limit the research check.",
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--skip-issuer-fetch", action="store_true")
    parser.add_argument(
        "--offline-fixture",
        type=pathlib.Path,
        help="Optional JSON file containing mocked raw proposals for offline dry runs.",
    )
    args = parser.parse_args()

    card_filter = (
        {c.strip().lower() for c in args.cards.split(",") if c.strip()}
        if args.cards.strip()
        else None
    )

    raw_override = None
    if args.offline_fixture:
        raw_override = json.loads(args.offline_fixture.read_text(encoding="utf-8"))

    start = time.monotonic()
    client = sc.ServiceAccountSheetsClient.from_env()
    summary = run_card_update_check(
        client,
        args.spreadsheet_id,
        os.environ.get("GEMINI_API_KEY", "").strip(),
        card_filter=card_filter,
        dry_run=args.dry_run,
        skip_issuer_fetch=args.skip_issuer_fetch,
        raw_proposals_override=raw_override,
    )
    total_s = max(0.0, time.monotonic() - start)
    st = summary["stats"]
    print(
        f"[updates] complete dry_run={summary['dry_run']} duration_s={total_s:.2f} "
        f"candidates={st['candidates']} added={st['added']} deduped={st['deduped']} "
        f"superseded={st['superseded']} invalid={st['invalid']} "
        f"official={st['official']} non_issuer={st['non_issuer']}",
        flush=True,
    )
    for row in summary.get("new_rows", []):
        print(
            f"[updates] proposal id={row[0]} tab={row[3]} key={row[4]!r} "
            f"field={row[5]!r} authority={row[10]!r} "
            f"current={row[6]!r} -> proposed={row[7]!r} "
            f"urls={row[12].replace(chr(10), ', ')}",
            flush=True,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
