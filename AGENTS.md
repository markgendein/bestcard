# Which Card? — Session & Architecture Notes (`AGENTS.md`)

> **Documentation Maintenance Rule (Mandatory):** Whenever architecture, Worker API routes, auth rules, GitHub Actions workflows, spreadsheet tabs/columns, or user-facing features change, update **all** affected docs in the same change:
> - `AGENTS.md` (this file — concise agent context & decisions)
> - `README.md` (project overview, commands, quick start)
> - `docs/architecture.md` (diagrams, flows, API table, security, observability)
> - `docs/setup.md` (local dev, secrets, OAuth URIs, deploy, `bestcard-sync` setup)
> - `docs/sheets-schema.md` (tab names, headers, primary keys, lifecycle rules)
> - `docs/reliability-backlog.md` (completed hardening items & open reliability backlog)

## Purpose & Goal
Fast, low-friction household credit card rewards lookup, transaction audit, and card-benefit update review tool for **Mark** and **Yael** across **Windows** (Edge/Chrome), **Android** (Chrome), and **iPhone** (Safari).

- **Primary UX:** Say or type a store (or tap a category pill) and immediately see the best card, earn rate, cardholder (**Mark** or **Yael**), runner-up, and watch-outs/caps.
- **Feedback Loop & Auditing:** Scheduled **SimpleFIN Bridge** audits flag "Wrong Card" spend and estimate **Missed Cash Back**; **Teach Rule** and **`🔧 Fix Me`** write directly to Google Sheets via the authenticated Cloudflare Worker API.
- **Card Benefit & Quarterly Updates:** A scheduled research agent (`scripts/check_card_updates.py` in `bestcard-sync`) checks official issuer sites + Gemini Google Search grounding and writes proposals to `Proposed_Updates` (never modifying live tabs automatically). Mark or Yael review each proposal in the **`Updates (N)`** tab with Official Issuer vs. Non-Issuer badges, source links, and individual **Accept / Reject** controls.
- **Data Ownership:** Household card data lives in Google Sheet `Household Credit Card Rewards (Mark & Yael)` (ID `1Bv3QU-Ufbz73ZX9ntPx3gPtH3oZMkNfCoG4IqLrQOcI`).

---

## Key Architecture Decisions

1. **Cloudflare Worker (`bestcard`) + Vanilla PWA (`public/`) + `bestcard-sync` GitHub Actions (Option 1)**
   - Replaced GitHub Pages + public CSV URLs + blind `no-cors` Google Form POSTs with a single Cloudflare Worker (`https://bestcard.markgendein.workers.dev`) serving static PWA assets from `public/` and authenticated `/api/*` routes (`run_worker_first: ["/api/*"]`).
   - Kept the lightweight vanilla HTML/JS frontend (`public/index.html`) to avoid unnecessary framework churn while keeping `MERCHANT_CATEGORY_CLUES` and `FALLBACK_DB` literals parseable by Python tests/scripts.
   - Kept scheduled jobs (SimpleFIN daily audit + card-benefits research) in the **private** companion repo `markgendein/bestcard-sync` on GitHub Actions to avoid Cloudflare Workers Free 50-subrequest/CPU limits on multi-site scraping and preserve working Python scripts.
   - Kept **Google Sheets API v4** (via Service Account RS256 JWT) as the backing store instead of migrating to Neon Postgres, because direct spreadsheet editing is valuable for this ~13-card household dataset.

2. **Worker-Native Google OAuth 2.0 + PKCE (`worker/auth/`)**
   - Mirrors `bill-tracker`'s proven zero-dependency Web Crypto OAuth 2.0 + PKCE (`S256`) flow, using `bc_oauth_state` and `bc_session` cookies, `scope=openid email profile`, `email_verified === true`, and per-request `ALLOWED_EMAILS` re-verification.
   - Hardened beyond `bill-tracker`:
     - **Tightened CSRF (`isSameOriginRequest`):** requires `Origin === url.origin` when present, or `X-Requested-With: fetch` when `Origin` is absent.
     - **Sliding 30-day session renewal:** re-signs `bc_session` automatically once `iat` is ≥ 15 days old.
     - **Timeouts & structured logging:** 10s timeouts on Google token/userinfo calls and structured JSON error logs (never logging tokens/secrets).
   - Works cleanly with **Google Advanced Protection** (user login only requests `openid email profile`; Sheet access uses the Service Account).
   - Fails closed outside `localhost` (`503` if unconfigured, `401` if unauthenticated).

3. **Safe Card-Benefits Review Workflow (`scripts/check_card_updates.py` + `Proposed_Updates`)**
   - **Never auto-applies updates.** Writes `Pending` rows to `Proposed_Updates`.
   - **Programmatic source authority verification:** marks `Official Issuer` only when verified against `OFFICIAL_ISSUER_DOMAINS` for that card/issuer (excluding search redirect wrappers); otherwise downgrades to `Non-Issuer` with an explicit warning note naming third-party domain(s).
   - **Deterministic deduplication & superseding:** `Update ID` = `upd-<sha256[:12]>` of `target_tab|target_key|field|proposed_value`. Previously `Pending`, `Applied`, or `Rejected` IDs are never re-proposed. Newer proposals for the same `(Target Tab, Target Key, Field)` mark older `Pending` rows `Superseded`.
   - **Drift guard & RAW writes on Accept:** `POST /api/updates/:id/decision` checks that the live cell still equals `Current Value` (`409 VALUE_DRIFT` otherwise, with `force: true` override) and writes with `valueInputOption=RAW` to prevent formula injection.

4. **Observability, Resiliency & Security**
   - Worker emits structured JSON logs with `requestId` (`cf-ray` or UUID), echoed as `X-Request-Id`, plus `observability.enabled: true` and `observability.traces.enabled: true` (`head_sampling_rate: 1`).
   - `worker/lib/http.ts` provides `fetchWithRetry()` with timeouts, exponential backoff on transient failures, and `safeExternalUrl()`.
   - `public/_headers` sets CSP, `X-Content-Type-Options: nosniff`, `Referrer-Policy`, and `X-Frame-Options: DENY`.
   - `public/sw.js` (`which-card-shell-v2`) excludes `/api/*` and refuses to cache redirected/cross-origin responses.
   - Python scripts use `scripts/http_retry.py` (`[http]` timing/retry logs) and `[updates]` summary logs.

5. **Lookup Engine, Linked Overrides & Audit Rules**
   - Lookup precedence: **Merchant Overrides** (local + Sheet, word-bounded short aliases ≤3 chars) → **Category Rules** → **Smart Merchant-to-Category Inference** → **AI-Assisted Fallback (`POST /api/classify-merchant` via Gemini Google Search)** → **Catch-All Default**.
   - **Category-linked overrides (`Merchant_Overrides!G`, `Linked Category`):** pure-category merchants (`Trader Joe's`, `Gelson's`, `Instacart`, `Uber Eats`, `Netflix`, `Home Depot`, `Lowe's`, `Mammoth Mountain`, etc.) dynamically resolve against `Category_Rules` so quarterly changes apply automatically.
   - AI fallback results are visibly labeled **Non-deterministic • Google Search** with a confidence score (0–100%), likely MCC, source links, and a one-tap **`Save as Override`** button. The AI only classifies the merchant→category; deterministic `Category_Rules` still pick the card.
   - `normalizeMatchText` strips curly/straight apostrophes and diacritics; whole-word matching + stopwords prevent false positives like `US Postal Service` → `Streaming Services`.
   - Date-window guards (`getDealStatus` / `resolveActiveRuleCard` / `is_deal_active`) hide future quarterly deals and flip expired promos automatically.
   - Soft tie-breaking via `Preference` column (`Cards!P`, lower = preferred: Fidelity Rewards Visa Signature = 1, Citi Double Cash = 2).
   - **Audit:** `best_pct is None` routes to `Review` (never `$0.00 Wrong Card`); `✕ Dismiss` marks `Audit_Findings` rows `Dismissed` via `POST /api/audit/dismiss` and `run_sync.py` preserves `Dismissed` status across daily re-syncs.
   - Household is primarily **Sam's Club** (quick-lookup pill replaced `Costco`, Cards filter uses `Visa`).

---

## Current Layout & Commands
- **Public App Repo:** `d:\code\bestcard` (`https://github.com/markgendein/bestcard`) → **Live URL:** `https://bestcard.markgendein.workers.dev`
- **Private Sync Repo:** `d:\code\bestcard-sync` (`https://github.com/markgendein/bestcard-sync`)
- **Sheet Tabs** (see [docs/sheets-schema.md](docs/sheets-schema.md)): `Cards`, `Category_Rules`, `Merchant_Overrides`, `Audit_Findings`, `Proposed_Updates`, `Form Responses 1`
- **Tests & Checks:**
  - `npm run typecheck` — TypeScript check for `worker/` and `tests/worker/`
  - `npm test` — Node native tests (`node:test`) for Worker API/auth (`tests/worker/*.test.ts`) + JS/UI logic (`tests/test_logic.mjs`)
  - `python -m unittest discover -s tests -v` — Python static, audit, inbox, sync, HTTP retry, and card-updates tests
  - `npm run deploy` — Typecheck + `wrangler deploy`
  - `npm run secrets:sync` — Hydrate `.dev.vars` from 1Password (`.dev.vars.tpl`)

---

## Upcoming Reminders
- Complete one-time Cloudflare deploy & OAuth redirect URI setup (see [docs/setup.md](docs/setup.md)).
- Unpublish the legacy Google Sheet public CSV URLs once `bestcard.markgendein.workers.dev` is live and both phones have re-installed the PWA.
- On **Feb 1, 2027**: review/accept proposed updates flipping `Everywhere Else (Catch-All)`, `Target`, and `Valencia Car Wash` away from OnePay CashRewards (dropping from 3% to 1.5%) to **Fidelity Rewards Visa (2%)** / **Citi Double Cash (2%)**.
- Link remaining credit cards (Citi Custom Cash, Citi Double Cash, Fidelity Rewards Visa, OnePay CashRewards) in SimpleFIN Bridge.
