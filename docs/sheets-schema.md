# Google Sheets Schema — `Household Credit Card Rewards (Mark & Yael)`

Spreadsheet ID: `1Bv3QU-Ufbz73ZX9ntPx3gPtH3oZMkNfCoG4IqLrQOcI`

All runtime reads and writes go through the Service Account (`GOOGLE_SERVICE_ACCOUNT_EMAIL` / `GOOGLE_SERVICE_ACCOUNT_JSON`). Direct spreadsheet editing remains supported.

---

## 1. `Cards` (`gid=0`)
- **Primary Key:** `Card Name`
- **Written by:** Humans, or Worker `POST /api/updates/:id/decision` (only after explicit Accept).

| Column | Header | Notes |
|---|---|---|
| A | `Card Name` | Unique canonical name referenced by rules, overrides, and proposals |
| B | `Issuer` | e.g., `Chase`, `Discover`, `Comenity / Bread Financial` |
| C | `Network` | `Visa`, `Mastercard`, `Amex`, or `Discover` (`Costco OK` filter = `Visa` only) |
| D | `Annual Fee` | e.g., `$0`, `$95` |
| E | `Cardholder` | `Mark` or `Yael` |
| F | `Status` | e.g., `Active` |
| G | `Base Earn Rate` | Catch-all rate text |
| H | `Bonus Categories & Multipliers` | Summary of bonus categories & rotating quarters |
| I | `Merchant-Specific Bonuses` | Specific merchant perks |
| J | `Spending Caps` | Quarterly/annual caps |
| K | `Annual Credits` | Statement/travel credits |
| L | `Acceptance Restrictions` | Costco/FTF/membership caveats |
| M | `Foreign Transaction Fee` | `None (0%)`, `1%`, `2.70%`, `3%` |
| N | `Best Used For` | Quick summary |
| O | `Notes` | Free-form notes |
| P | `Preference` | Soft tie-breaker integer (lower = preferred; Fidelity = `1`, Citi Double Cash = `2`) |

---

## 2. `Category_Rules` (`gid=1808788096`)
- **Primary Key:** `Category`
- **Written by:** Humans, or Worker `POST /api/updates/:id/decision` (only after explicit Accept).

| Column | Header | Notes |
|---|---|---|
| A | `Category` | Canonical category name (must include `Everywhere Else (Catch-All)`) |
| B | `#1 Best Card` | Exact card name (or `/` list for ties) |
| C | `#1 Earn Rate` | Supports date guards (`Q1 2027`, `through Jan 31, 2027`, `ongoing`) |
| D | `#1 Key Condition / Notes` | Conditions / activation notes |
| E | `#2 Best Card` | Backup / active fallback when `#1` is outside its date window |
| F | `#2 Earn Rate` | Backup earn rate |
| G | `#2 Key Condition / Notes` | Backup conditions |
| H | `Watch-Out` | Highlighted warning banner in lookup UI |

---

## 3. `Merchant_Overrides` (`gid=747958967`)
- **Primary Key:** `Merchant Name`
- **Written by:** Worker `POST /api/overrides`, Worker `POST /api/fix-me` (when `suggestedOverride` present), Worker `POST /api/updates/:id/decision`, or `scripts/process_rule_inbox.py`.

| Column | Header |
|---|---|
| A | `Merchant Name` |
| B | `Keywords / Aliases` |
| C | `Best Card` |
| D | `Effective Rate` |
| E | `Backup Card` |
| F | `MCC / Category Note` |
| G | `Linked Category` (optional — when set, dynamically resolves best card, earn rate, backup, and date window from `Category_Rules`) |

---

## 4. `Audit_Findings` (`gid=2084660315`)
- **Written by:** `scripts/audit_transactions.py` / `scripts/run_sync.py` (daily clear + rewrite).

| Column | Header |
|---|---|
| A | `Date` |
| B | `Amount` |
| C | `Merchant` |
| D | `Matched Category` |
| E | `Card Used` |
| F | `Cardholder` |
| G | `Recommended Card` |
| H | `Recommended Rate` |
| I | `Status` (`OK`, `OK (Offer)`, `OK (Tie)`, `Backup OK`, `Review`, `Wrong Card`, `Dismissed`) |
| J | `Missed Cash Back` |
| K | `Notes` |
| L | `Audited At` |

---

## 5. `Proposed_Updates` (`sheetId=372373251`)
- **Primary Key:** `Update ID` (`upd-<12-hex-sha256>` of `target_tab|target_key|field|proposed_value`)
- **Written by:** `scripts/check_card_updates.py` (appends `Pending`, marks replaced `Pending` rows `Superseded`) and Worker `POST /api/updates/:id/decision` (updates `O:Q`).

| Column | Header | Notes |
|---|---|---|
| A | `Update ID` | Deterministic hash ID for deduplication across all statuses |
| B | `Detected At` | UTC ISO-8601 timestamp |
| C | `Change Type` | `Quarterly Category`, `Earn Rate`, `Benefit / Credit`, `Cap / Fee`, `Promo Expiry` |
| D | `Target Tab` | Whitelisted: `Cards`, `Category_Rules`, or `Merchant_Overrides` |
| E | `Target Key` | Exact primary key in Target Tab |
| F | `Field` | Exact existing column header in Target Tab |
| G | `Current Value` | Cell snapshot when detected (checked by Worker `VALUE_DRIFT` guard) |
| H | `Proposed Value` | Replacement cell text (written with `valueInputOption=RAW`) |
| I | `Effective Window` | e.g. `Q1 2027 (Jan 1 - Mar 31, 2027)` or `Ongoing` |
| J | `Summary / Rationale` | Plain-language explanation for Mark & Yael |
| K | `Source Authority` | `Official Issuer` or `Non-Issuer` (verified programmatically) |
| L | `Source Name` | Issuer or publication name |
| M | `Source URLs` | Newline-separated `http(s)://` URLs |
| N | `Source Note` | Warning note when non-issuer or verification context |
| O | `Status` | `Pending`, `Applied`, `Rejected`, or `Superseded` |
| P | `Decided At` | UTC ISO-8601 timestamp |
| Q | `Decided By` | Email of household member who accepted/rejected |

---

## 6. `Form Responses 1` (`gid=7127575`)
- **Legacy inbox + `[FIX ME]` feedback log.** Still used to log `[FIX ME]` feedback from `POST /api/fix-me` (with `Status` set to `Processed (YYYY-MM-DD)` or `Needs Code Review (YYYY-MM-DD)`).

| Column | Header |
|---|---|
| A | `Timestamp` |
| B | `Request` |
| C | `Details` |
| D | `Status` |
