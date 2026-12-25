# Which Card? — Session & Architecture Notes (`AGENTS.md`)

> **Maintenance Rule:** Always keep `AGENTS.md` updated whenever architecture, workflows, spreadsheet tabs, or automation change.

## Purpose & Goal
Build a fast, low-friction household credit card rewards lookup and transaction-audit tool for **Mark** and **Yael** usable across **Windows** (Edge/Chrome), **Android** (Chrome), and **iPhone** (Safari) without fighting chat UIs or unreliable assistant memory.

- **Primary UX:** Say or type where you are shopping (or tap a category pill) and immediately see the best card, earn rate, cardholder (**Mark** or **Yael**), runner-up, and relevant watch-outs/caps.
- **Feedback Loop & Auditing:** Automatically audit recent credit card transactions via **SimpleFIN Bridge** to flag "Wrong Card" spend (with estimated **Missed Cash Back**), and let Mark or Yael teach exceptions by voice or text (e.g., *"Ca Del Sole is a restaurant"*) right inside the PWA.
- **Data Ownership & Maintenance:** Keep household card data in a Google Sheet (`Household Credit Card Rewards (Mark & Yael)`, ID `1Bv3QU-Ufbz73ZX9ntPx3gPtH3oZMkNfCoG4IqLrQOcI`) under Mark and Yael's control so updates happen cleanly via the Sheet or scheduled automation.

---

## Evolution & Key Decisions

1. **Replaced OneDrive + Copilot with Google Sheets + Custom PWA**
   - Private OneDrive URLs could not be read directly, and Copilot repeatedly ignored instructions to consult the spreadsheet or required awkward navigation.
   - Migrated the 13-card portfolio, category rules, and merchant overrides into a Google Sheet shared between Mark and Yael so updates can be made directly to the sheet.

2. **Abandoned Google Apps Script Web App Due to Google Advanced Protection**
   - An initial Apps Script backend (`Code.gs` + `Index.html`) hit Google's **Advanced Protection Program** (`Error 400: policy_enforced`) on Mark's account because unverified personal OAuth scripts are blocked.
   - Rather than bypassing Advanced Protection or leaving Yael's account unprotected, we pivoted to a **Zero-OAuth Static PWA** hosted on **GitHub Pages** (`https://github.com/markgendein/bestcard` -> `https://markgendein.github.io/bestcard/`).

3. **Live Read-Only CSV Feeds + Local Caching**
   - Published the Google Sheet tabs as read-only CSVs (`Cards`, `Category_Rules`, `Merchant_Overrides`, and `Audit_Findings`) so the static browser app fetches updates over HTTPS without OAuth prompts.
   - Added `localStorage` caching, built-in fallback data, and `AbortController` fetch timeouts so the UI never stays stuck on `Loading...` and still works with weak/spotty store cell signal.

4. **Voice Dictation & Optional Spoken Readout**
   - Added browser speech recognition (`SpeechRecognition` / `webkitSpeechRecognition`) with phrase cleanup (stripping conversational prefixes like *"which card should I use at..."*), interim feedback, graceful fallback to the device keyboard mic, and an optional **Voice Out** (`speechSynthesis`) toggle.

5. **All Cards Browse/Filter View & PWA Metadata**
   - Added a second view (**All Cards**) with text search and filter chips (`All`, `Mark`, `Yael`, `Costco OK`, `No FTF`, `$0 Fee`) to inspect card details, caps, fees, and acceptance notes.
   - Corrected **Costco OK** to **Visa only** (U.S. Costco warehouses and gas pumps accept Visa only in-store; Mastercard works on `Costco.com` only, and Citi Custom Cash excludes wholesale clubs).
   - Linked `manifest.webmanifest`, stylized dark-blue credit card PNG icons (`icon-180.png`, `icon-192.png`, `icon-512.png`, sized within Android's maskable circular safe zone), and a lightweight network-first same-origin Service Worker (`sw.js`) for standalone WebAPK installation (badge-free on Android Chrome) and offline app-shell caching across Windows, Android, and iPhone.

6. **Merchant-to-Category Inference, Punctuation Normalization & Active-Deal Date Guards**
   - When a query (such as *"Ralphs"*) is not explicitly in `Merchant_Overrides` or directly matched in `Category_Rules`, the lookup engine infers the merchant's spend category before falling back to the general catch-all card.
   - Displays the resolved/inferred category clearly on the result card. Expanded clues to cover groceries, gas, dining (including delis/bagels/fast-casual), drugstores, Amazon, Walmart, online retail, streaming, travel, vacation rentals, utilities, entertainment, home improvement, and department stores.
   - Added `normalizeMatchText` (both in `index.html` and `scripts/audit_transactions.py`) to strip smart/curly apostrophes (`’` typed by iPhone keyboards), straight apostrophes, quotes, and diacritics so `"Kohl’s"`, `"Kohl's"`, and `"Kohls"` (plus `"Macy’s"`, `"Trader Joe’s"`, `"Sam’s Club"`, etc.) all match identically.
   - Tightened category token fallback with generic stopwords (`service`, `store`, `shop`, `club`, etc.) and whole-word matching so merchants like `US Postal Service` don't falsely match `Streaming Services`.
   - Added automatic deal date-window guards (`getDealStatus` / `resolveActiveRuleCard` in `index.html` and `is_deal_active` in `scripts/audit_transactions.py`) so future quarterly deals (e.g., `Q1 2027`) or expired promos (e.g., `through Jan 31, 2027`) are never recommended outside their active window and automatically fall back to the active `#2` card.
   - Added soft tie-breaking via a **`Preference`** column (`Cards!P`, lower number = higher preference, currently **Fidelity Rewards Visa Signature = 1**, **Citi Double Cash = 2**): higher earn rate always wins, and equal-rate ties pick the preferred card.

7. **Q4 2026 / Q1 2027 Rewards Audit & Upcoming Calendar Dates**
   - Audited and updated all Google Sheet tabs (and synced `FALLBACK_DB` in `index.html`):
     - Fixed **Costco** `#1` to **AAA Daily Advantage (3% Visa)**, backup **Fidelity Rewards Visa (2% Visa)** / **BofA Custom Cash (2% Visa)**.
     - Updated **Dining / Restaurants** & **Starbucks** for Chase Freedom Flex's **7% Q4 2026 stacked** rate (3% base + 4% rotating, activate by Dec 14, 2026; backup **Discover It 5% Q4 2026**).
     - Removed outdated Q4 2026 Discover Amazon 5% note; added **Utilities** (Discover Q4 5%), **Entertainment & Live Events** (Discover Q4 5% / Citi Custom Cash Live Entertainment 5%), **Home Improvement / Hardware** (Discover Q1 2027 5%), and **Department Stores** (Discover Q1 2027 5%).
     - Noted upcoming **Jan 31, 2027** expiration of OnePay's 3% catch-all intro (flip catch-all / `Target` / `Valencia Car Wash` to **Citi Double Cash 2%** / **Fidelity Visa 2%** on Feb 1, 2027).

8. **SimpleFIN Transaction Audit, Missed Cash Back & `Audit` Tab**
   - Connected **SimpleFIN Bridge** (chosen over Teller.io for broader issuer coverage including AAA/Comenity and Sam's Club/Synchrony; Access URL stored outside git in `~/.bestcard/simplefin_access_url.txt` and encrypted in GitHub Secrets).
   - Built `scripts/claim_simplefin.py` and `scripts/audit_transactions.py` to pull recent posted credit card charges, skip checking accounts, detect 1-to-1 targeted statement-offer credits (e.g., `Offer:Ralphs`), classify each charge (`OK`, `OK (Offer)`, `OK (Tie)`, `Backup OK`, `Review`, `Wrong Card` — never flagging `$0.00` cash-back-difference ties as `Wrong Card`), estimate **`Missed Cash Back`** (`used%` vs. `best%`), and write to the `Audit_Findings` tab (`gid=2084660315`).
   - Added a 3rd tab in `index.html` (**Audit**) reading `Audit_Findings` as a read-only CSV with filter pills (`Wrong Card`, `Review`, `Backup OK`, `All`), total missed cash back summary, and per-card **`Cash back difference`** badges — keeping zero bank credentials in the browser.

9. **In-App Teach Exception Flow, `🔧 Fix Me` Feedback & Silent Google Form Rule Inbox**
   - Saying or typing an exception in `index.html` (e.g., *"Ca Del Sole is a restaurant"*, *"Always use AAA Daily Advantage at Local Market"*) or tapping **`✏️ Teach Rule`** on an Audit card opens a confirmation card.
   - Tapping **`🔧 Fix Me`** on any Quick Lookup result card opens an inline feedback drawer (with quick reason chips + free text) that silently `POST`s `[FIX ME]` context + feedback to the linked Google Form (`Form Responses 1`).
   - Tapping **`☁️ Save & Send to Sheet`** / **`☁️ Send Feedback`** saves resolved overrides immediately to `localStorage` (`which_card_local_overrides_v1`) and silently `POST`s (`mode: "no-cors"`) to `Which Card Rule Inbox` (`Form Responses 1` tab, `gid=7127575`) with zero login or Mail app hop on Android and iPhone.
   - Built `scripts/process_rule_inbox.py` (with optional `GEMINI_API_KEY` REST fallback for free-form requests) to convert actionable requests into `Merchant_Overrides` rows (`Processed (YYYY-MM-DD)`) and tag matching-logic `[FIX ME]` bug reports as `Needs Code Review (YYYY-MM-DD)` for agent code fixes.

10. **Cloud Scheduling via Private GitHub Repo (`bestcard-sync`) + Google Service Account**
    - Because `markgendein/bestcard` is public (for GitHub Pages), its GitHub Actions logs would be public. Instead, scheduled execution runs in a **private** companion repo (`markgendein/bestcard-sync`) using `.github/workflows/daily-sync.yml` (template at `scripts/github-actions-template/daily-sync.yml`), which checks out `markgendein/bestcard` at runtime (zero duplicated code).
    - Uses a **Google Cloud Service Account** (`scripts/sheets_client.py` + `GOOGLE_SERVICE_ACCOUNT_JSON` secret, shared as Editor on the spreadsheet) to bypass Google Advanced Protection and run headless.
    - Runs `scripts/run_sync.py` daily at ~6:23 AM PT (`23 14 * * *` UTC, off-peak minute, using `actions/checkout@v7` and `actions/setup-python@v7`) and via manual `workflow_dispatch`: processes `Form Responses 1` -> `Merchant_Overrides` first, then audits the last 14 days of SimpleFIN transactions -> `Audit_Findings`.
    - Added shared HTTP resilience & observability (`scripts/http_retry.py`) used by SimpleFIN, Google Sheets API, and Gemini fallback calls: 60s request timeout, up to 3 automatic retries with backoff (`5s`, `15s`, `30s`, respecting `Retry-After`) on timeouts/network errors/HTTP `408`/`429`/`5xx`, and structured `[http]` per-request duration and retry logging (`service=`, `op=`, `attempt=`, `status=`, `duration_s=`, `retries=`, `outcome=`) plus total sync `duration_s`.

11. **Automated Testing & Dev Tooling**
    - Added Node.js JS/DOM unit tests (`tests/test_logic.mjs`, run via `node --test tests/test_logic.mjs`), Python static/audit/inbox/sync/HTTP-retry unit tests (`tests/test_bestcard.py`, `tests/test_audit.py`, `tests/test_rule_inbox.py`, `tests/test_sync.py`, `tests/test_http_retry.py`, run via `python -m unittest discover -s tests -v`), and a browser test runner (`tests/test_app.html`).
    - Added project-scoped Antigravity `PreToolUse` hook (`.agents/hooks.json` + `.agents/allow-evaluate-script.mjs`) to auto-allow Chrome DevTools `evaluate_script` in this workspace.

---

## Current Repository & Maintenance Workflow
- **Local Repo Path:** `C:\Users\mark\OneDrive\code\bestcard`
- **Public App Repo:** `https://github.com/markgendein/bestcard` -> **Live URL:** `https://markgendein.github.io/bestcard/`
- **Private Sync Repo:** `https://github.com/markgendein/bestcard-sync` (holds encrypted secrets `SIMPLEFIN_ACCESS_URL`, `GOOGLE_SERVICE_ACCOUNT_JSON`, optional `GEMINI_API_KEY`, and `.github/workflows/daily-sync.yml`)
- **Google Sheet (`1Bv3QU-Ufbz73ZX9ntPx3gPtH3oZMkNfCoG4IqLrQOcI`) Tabs:**
  - `Cards` (`gid=0`)
  - `Category_Rules` (`gid=1808788096`)
  - `Merchant_Overrides` (`gid=747958967`)
  - `Audit_Findings` (`gid=2084660315`)
  - `Form Responses 1` (`gid=7127575`, linked to Google Form `Which Card Rule Inbox`, with `Status` in Column D)
- **Day-to-Day Updates:**
  - Add exceptions directly from Android/iPhone via **`✏️ Teach Rule`** or voice/text in the PWA (synced daily by `bestcard-sync`, or trigger **Run workflow** manually).
  - Update cards or quarterly rotating categories directly in the Google Sheet.
- **App / Script Changes:** Edit `index.html` or `scripts/*.py`, run `node --test tests/test_logic.mjs` and `python -m unittest discover -s tests -v`, update `AGENTS.md`, and push to `main` (both GitHub Pages and `bestcard-sync` pick up `main` automatically).

---

## Suggested Next Steps
- Link remaining credit cards (Citi Custom Cash, Citi Double Cash, Fidelity Rewards Visa, OnePay CashRewards) in SimpleFIN Bridge; `bestcard-sync` will audit them automatically on the next run.
- Decide whether to add Mark's **Chase Freedom Unlimited (9076)** (seen in SimpleFIN) to the `Cards` tab if it sees regular spend.
- On **Jan 1, 2027**: activate Q1 2027 5% categories (Freedom Flex: Grocery & Streaming; Discover It: Grocery, Home Improvement, Department Stores) and refresh `Category_Rules`.
- On **Feb 1, 2027**: flip `Everywhere Else (Catch-All)`, `Target`, and `Valencia Car Wash` from OnePay CashRewards (dropping from 3% to 1.5%) to **Citi Double Cash (2%)** / **Fidelity Rewards Visa (2%)**.
