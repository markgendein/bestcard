# Reliability, Resiliency & Testing Backlog

Tracks completed hardening from the Cloudflare Worker migration & reliability review (2027-01-01) and remaining follow-up items.

---

## Completed (2027-01-01)

### Security & Authentication
- **Moved behind authenticated Cloudflare Worker (`worker/`):** Removed public published Google Sheet CSV URLs and blind `no-cors` Google Form endpoints from `public/index.html`.
- **Fail-closed Google OAuth 2.0 + PKCE (`S256`):** Implemented in `worker/auth/googleOAuth.ts` and `worker/auth/session.ts` with `email_verified === true`, per-request `ALLOWED_EMAILS` revocation check, and `devBypass` restricted strictly to `localhost` when `GOOGLE_OAUTH_CLIENT_ID` is unset.
- **Tightened CSRF protection:** `isSameOriginRequest()` requires `Origin === url.origin` when present, or `X-Requested-With: fetch` when `Origin` is absent (`403` otherwise).
- **Sliding 30-day session renewal:** Renews `bc_session` once `iat` is ≥ 15 days old so active phones stay signed in without sacrificing instant allowlist revocation.
- **Formula-injection & XSS defenses:**
  - All Google Sheets writes (`upsertMerchantOverride`, `appendFixMeFeedback`, `decideProposedUpdate`) use `valueInputOption=RAW`.
  - `safeExternalUrl()` (Worker + frontend) accepts only `http:` / `https:` URLs for source links.
  - `public/_headers` sets CSP, `X-Content-Type-Options: nosniff`, `Referrer-Policy: strict-origin-when-cross-origin`, and `X-Frame-Options: DENY`.
- **Sensitive cache scrubbing:** Signing out or hitting `401` clears `auditFindings` and `proposedUpdates` from `localStorage`.

### Resiliency & Data Integrity
- **Upstream timeouts & retries (`worker/lib/http.ts`):** `fetchWithRetry()` enforces `AbortSignal.timeout` (12s default; 10s for OAuth) with exponential backoff on timeouts, network errors, and transient HTTP `408`/`429`/`5xx` (idempotent calls only; `POST :append` uses `retries: 0` to prevent duplicate rows).
- **Service Account token caching (`worker/sheets/googleAuth.ts`):** Caches OAuth2 tokens per isolate and refreshes 5 minutes before expiry to cut latency and Google token endpoint traffic.
- **Safe card-updates acceptance (`worker/sheets/sheetsClient.ts`):**
  - Target tab whitelist (`Cards`, `Category_Rules`, `Merchant_Overrides`) and exact header verification.
  - Idempotent repeat Accept/Reject, `409 ALREADY_DECIDED` conflict handling, and `409 VALUE_DRIFT` guard with explicit `Force Apply` UI confirmation.
- **Deterministic provenance & deduplication (`scripts/check_card_updates.py`):**
  - Independently verifies source URLs against `OFFICIAL_ISSUER_DOMAINS`; downgrades unverified/redirect/blog links to `Non-Issuer` with explicit warning notes.
  - Uses deterministic `Update ID` hashes across all statuses so rejected changes are never re-proposed; marks replaced `Pending` rows `Superseded`.
- **Offline PWA hardening (`public/sw.js` & `public/index.html`):**
  - Service worker (`which-card-shell-v2`) never intercepts `/api/*` and refuses redirected/cross-origin cache entries.
  - Online/offline banner disables mutation buttons while offline while keeping cached Quick Lookup working in-store.
- **Workflow arg safety:** `card-updates.yml` uses a bash array (`"${ARGS[@]}"`) so card names with spaces don't split.

### Observability
- **Cloudflare Workers Logs & Traces:** Enabled explicitly in `wrangler.jsonc` (`observability.enabled: true`, `observability.traces.enabled: true`, `head_sampling_rate: 1`).
- **Correlation IDs & structured JSON logs:** Every `/api/*` response includes `X-Request-Id` (`cf-ray` or UUID) matching structured JSON logs (`api_request`, `upstream_retry`, `upstream_error`, `oauth_callback_error`, `api_error`) with zero secret/token logging.
- **Python sync telemetry:** `scripts/http_retry.py` emits `[http]` attempt/duration/retry logs (redacting SimpleFIN credentials), and `scripts/check_card_updates.py` emits `[updates]` run summaries.

### Test Suite
- Added native `node:test` Worker suite (`tests/worker/auth.test.ts`, `tests/worker/api.test.ts`) so Worker tests run without native Rollup addons blocked by Windows ARM64 Application Control, and Python card-updates suite (`tests/test_card_updates.py`).
- Fixed date-sensitive test flakes in `tests/test_rule_inbox.py` (pinned `as_of=datetime.date(2026, 12, 10)`) and `tests/test_logic.mjs` (pinned Q4 2026 inference snapshot test).
- **Merchant Overrides overhaul & `Linked Category`:** Cleaned live `Merchant_Overrides` (removed `Costco`, `Costco Gas`, and accidental `Wrong category — this` Fix Me row; added `Gelson's`; split `Uber` vs `Uber Eats`; updated `Mammoth Mountain` MCC 7999 + Bars & Eateries note and `Instacart` MCC 5411 link), added word-bounded short alias matching (`<= 3` chars), and fixed the `Fix Me` `"Wrong category — this"` parser bug.
- **Deterministic-first AI lookup fallback (`POST /api/classify-merchant`):** Falls back to Gemini (`gemini-3.1-flash-lite`) with Google Search grounding only when local deterministic rules miss, clearly displaying confidence score, MCC guess, sources, and one-tap **Save as Override** (linked to `Category_Rules`).
- **Audit `$0.00` Wrong Card fix & persistent `✕ Dismiss`:** Routes unknown/unparseable earn rates to `Review` instead of `$0.00 Wrong Card`, hides `$0.00` Wrong Card rows in the UI, and persists `Dismissed` status across daily `run_sync.py` runs via `POST /api/audit/dismiss`.
- **Rate-limit (`429`) propagation & inline `Updates` error state:** Added `UpstreamHttpError` so upstream Google Sheets / Gemini `429` responses propagate HTTP `429` + `Retry-After` + `code: "RATE_LIMITED"` + `requestId`, added global `#appAlertBanner` with automatic backoff countdown, and persisted `updateErrorState` inside `Updates` cards (e.g. `TARGET_ROW_NOT_FOUND` hint to reject stale renamed rows) so `finally { renderUpdates(); }` never wipes errors.
- **Quarter-aware rotating-category audit rates (`scripts/audit_transactions.py`):** Updated `estimate_used_rate_pct()` to accept `as_of=tx_date` and parse rotating quarter calendars (`YYYY Q Categories: Q1=...` and `Q# YYYY=...`) for `Chase Freedom (Legacy)` (also consulting `Chase Freedom Flex` so historical quarters like Q4 2026 resolve even after Legacy's cell rolls forward), `Chase Freedom Flex` (`7%` dining / `5%` other when active), and `Discover It` (`5%` when active). Fixes bogus `1%` `Wrong Card` flags on Dec 2026 `Chase Freedom (Legacy)` dining charges (e.g., `In-N-Out Burger` `$46.64`, `Main Street Pizza & Tap`, `The Warming Hut`, `McDonald's`).

---

## Backlog (Deferred / Future Improvements)

### High Priority
- [ ] **Unpublish legacy public Google Sheet CSVs** after deploying `bestcard.markgendein.workers.dev` and re-installing PWAs on both phones.
- [ ] **Concurrency control on `decideProposedUpdate`:** Right now two household members tapping Accept/Reject on the exact same row simultaneously rely on last-write-wins for `O:Q`. Low risk for a 2-person household; could add conditional etag/timestamp check or append-only audit log if needed.
- [ ] **Alerting on failed scheduled GitHub Actions runs:** Verify GitHub email notifications are enabled for failed `daily-sync.yml` and `card-updates.yml` runs (or surface last successful run timestamps inside the app via a small `Sync_Meta` row).

### Medium Priority
- [ ] **Structured `Sync_Meta` heartbeat row:** Write `last_audit_at`, `last_card_check_at`, and `last_card_check_status` to the Sheet so the UI can warn if a scheduled job stops running for >48h / >7d.
- [ ] **Lower trace sampling rate (`head_sampling_rate: 0.1`)** once production rollout stabilizes (matching `bill-tracker`).
- [ ] **Playwright/browser E2E smoke test** against local `wrangler dev` covering Sign-In redirect error states, Updates tab Accept/Reject flow, and offline toggle.
- [ ] **Handle Issuer Pages with Heavy Bot Protection:** Some issuers (e.g., Amex, Chase, Citi) may return 403/JS shells to GitHub Actions HTTP fetches; monitor `issuer_fetch_ok`/`issuer_fetch_fail` logs after the first few runs and tune `ISSUER_SOURCES` or add an Antigravity browser check recipe.
- [ ] **Check `esbuild`/`workerd` `allowScripts`:** Review `npm install-scripts ls` if local `wrangler dev` requires native `workerd` postinstall.

### Low Priority
- [ ] **Atomic `values:batchUpdate` for `Accept`:** Combine the target cell write and `Proposed_Updates!O:Q` status write into one `values:batchUpdate` call (`valueInputOption: "RAW"`) to eliminate the tiny window where a target cell updates without marking `Applied`.
- [ ] **Strict CSP cleanup:** Remove `'unsafe-inline'` from `public/_headers` `script-src`/`style-src` if the frontend is ever split into external `.js`/`.css` files or bundled via Vite.
- [ ] **In-app undo / revert for `Applied` proposals:** Add a one-tap "Revert to Previous Value" action on `Applied` rows using `Current Value` (checked via the same drift guard).
- [ ] **Full `bestcard-sync` script parity test:** Add a CI check verifying `scripts/github-actions-template/*.yml` matches `bestcard-sync/.github/workflows/*.yml`.

---

## Feature Backlog

- [ ] **Use SimpleFIN transaction data to improve merchant coding & rule creation:** Explore using historical SimpleFIN descriptions, categories, payees, and patterns from transaction audits to automatically suggest/refine `Merchant_Overrides` and `Linked Category` mappings (complementing manual **Teach Rule** and **`🔧 Fix Me`** feedback).
- [ ] **Quarterly & Annual Spending Cap Tracking:** Track cumulative spend toward rotating and annual bonus caps (e.g., `$1,500/qtr` on Chase Freedom Flex and Discover It, `$500/yr` on AAA Daily Advantage) — or provide a quick "Cap Reached" toggle — so switching to a backup card like `Chase Freedom (Legacy)` after hitting a cap isn't flagged as suboptimal in audits or Quick Lookup.

