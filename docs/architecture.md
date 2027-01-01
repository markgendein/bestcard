# Architecture — Which Card?

A single Cloudflare Worker (`bestcard`) serves the static mobile-first PWA (`public/`) and authenticated `/api/*` backend backed by **Google Sheets API v4**. Scheduled background jobs (daily SimpleFIN transaction auditing and twice-weekly card-benefits research) run in the private companion repo **`markgendein/bestcard-sync`** via GitHub Actions.

---

## System Overview

```mermaid
flowchart LR
  Phone["PWA (Windows / Android / iPhone)"] -->|"HTTPS + HttpOnly bc_session cookie"| Worker["Cloudflare Worker (bestcard)"]
  Worker -->|"Static Assets (SPA)"| Public["public/ (index.html, sw.js, icons)"]
  Worker -->|"OAuth 2.0 + PKCE (S256)"| GoogleOAuth["Google Identity"]
  Worker -->|"RS256 Service Account JWT"| Sheets["Google Sheets API v4"]

  subgraph Sync["markgendein/bestcard-sync (Private GitHub Actions)"]
    Daily["daily-sync.yml -> run_sync.py"]
    Updates["card-updates.yml -> check_card_updates.py"]
  end

  Daily -->|"Read posted charges"| SimpleFIN["SimpleFIN Bridge"]
  Daily -->|"Read rules / write Audit_Findings"| Sheets
  Updates -->|"Fetch official pages"| Issuers["Official Issuer Sites"]
  Updates -->|"Search-grounded extraction"| Gemini["Gemini API (google_search)"]
  Updates -->|"Append Pending rows ONLY"| Sheets
```

---

## Repository Layout

```text
public/                         Static PWA assets served by Cloudflare Workers Assets
  index.html                    Single-file vanilla PWA (Lookup, Cards, Audit, Updates)
  manifest.webmanifest          Root-scoped PWA manifest (start_url: "/")
  sw.js                         Network-first shell SW (excludes /api/* & redirects)
  _headers                      CSP, nosniff, X-Frame-Options, Referrer-Policy
  icon-{180,192,512}.png        Launcher icons
worker/                         Cloudflare Worker API runtime (TypeScript)
  index.ts                      Router, CSRF/auth guard, X-Request-Id, JSON logging
  lib/http.ts                   fetchWithRetry() + safeExternalUrl()
  lib/classifyMerchant.ts       Gemini Google Search fallback classifier (confidence + MCC + sources)
  auth/session.ts               HMAC cookies, PKCE, allowlist, tightened CSRF check
  auth/googleOAuth.ts           OAuth 2.0 + PKCE flow, sliding 30-day session renewal
  sheets/googleAuth.ts          RS256 Service Account JWT + isolate-level token cache
  sheets/sheetsClient.ts        Sheets v4 client (batchGet, RAW writes, drift guard)
scripts/                        Python automation executed by bestcard-sync & CLI
  run_sync.py                   Daily rule-inbox processing + SimpleFIN audit
  audit_transactions.py         Transaction matching, offers, missed cash back
  process_rule_inbox.py         Rule parser + optional Gemini fallback
  check_card_updates.py         Issuer fetch + Gemini Search + provenance verifier
  sheets_client.py              Python Sheets v4 Service Account client
  http_retry.py                 Shared timeout/retry/backoff + [http] timing logger
  github-actions-template/      Templates mirrored in bestcard-sync/.github/workflows/
tests/
  worker/                       node:test TS tests for auth, CSRF, API, RAW writes, drift guard
  test_logic.mjs                Node VM tests for lookup, Teach Rule, Fix Me, Updates tab
  test_bestcard.py              Static/PWA/security-header/fallback-DB checks
  test_audit.py                 SimpleFIN audit & offer-matching tests
  test_rule_inbox.py            Rule inbox parser tests (pinned dates)
  test_sync.py                  Unified run_sync tests
  test_card_updates.py          Issuer verification, dedupe, supersede & workflow tests
  test_http_retry.py            HTTP retry/backoff & credential-redaction tests
  test_app.html                 Manual browser iframe test runner
docs/                           architecture.md, setup.md, sheets-schema.md, reliability-backlog.md
```

---

## Card-Benefits Update & Review Lifecycle

```mermaid
sequenceDiagram
  participant GH as GitHub Actions (card-updates.yml)
  participant Issuers as Official Issuer Pages
  participant AI as Gemini API (google_search)
  participant Sheet as Google Sheet
  participant UI as PWA Updates (N) Tab
  participant W as Cloudflare Worker

  GH->>Sheet: Read Cards, Category_Rules, Merchant_Overrides, Proposed_Updates
  GH->>Issuers: Fetch curated official URLs (HTML -> text, 12 KB cap)
  GH->>AI: Compare live Sheet vs issuer text + Search grounding
  AI-->>GH: Candidate changes + cited URLs + groundingMetadata
  GH->>GH: Verify OFFICIAL_ISSUER_DOMAINS, dedupe Update ID, mark Superseded
  GH->>Sheet: Append Pending rows to Proposed_Updates ONLY
  UI->>W: GET /api/data
  W-->>UI: Live data + pendingUpdates count
  UI->>UI: Show Updates (N) badge & Quick Lookup banner
  UI->>W: POST /api/updates/:id/decision { decision, force? }
  W->>Sheet: Check status + drift guard -> write cell (RAW) -> mark Applied/Rejected
```

**Safety guarantees:**
- The scheduled agent **never** writes to `Cards`, `Category_Rules`, or `Merchant_Overrides`.
- Source authority (`Official Issuer` vs. `Non-Issuer`) is verified deterministically in Python against `OFFICIAL_ISSUER_DOMAINS` for each card; search redirect URLs and third-party blogs are always downgraded to `Non-Issuer` with an explicit warning note.
- Previously `Pending`, `Applied`, or `Rejected` `Update ID`s (`upd-<sha256[:12]>`) are skipped so rejected changes are not re-proposed.
- Accepting checks that the live cell still matches `Current Value` (`409 VALUE_DRIFT` if edited manually, with an explicit `Force Apply` button) and writes with `valueInputOption=RAW` to prevent spreadsheet formula injection.

---

## API Endpoints

| Method | Route | Auth | Purpose |
|---|---|---|---|
| `GET` | `/api/health` | Public | Minimal liveness check (`{ ok, mode, authEnabled, timestamp }`) |
| `GET` | `/api/auth/session` | Public | Returns session state & user profile (refreshes cookie if ≥15d old) |
| `GET` | `/api/auth/login` | Public | Starts Google OAuth 2.0 + PKCE `S256` redirect |
| `GET` | `/api/auth/callback` | Public | Validates state/PKCE/verified email/allowlist, sets `bc_session` |
| `POST` | `/api/auth/logout` | Public | Clears `bc_session` cookie |
| `GET` | `/api/data` | Required | Single `values:batchGet` reading all 5 active tabs |
| `POST` | `/api/overrides` | Required | Upserts a row in `Merchant_Overrides` (`A:G`, incl. `Linked Category`, `RAW`) |
| `POST` | `/api/fix-me` | Required | Logs `[FIX ME]` feedback to `Form Responses 1` (and upserts `suggestedOverride` if provided) |
| `POST` | `/api/classify-merchant` | Required | Gemini Search-grounded merchant→category fallback (confidence, MCC, source links) |
| `POST` | `/api/audit/dismiss` | Required | Marks matching `Audit_Findings` row `Dismissed` (`RAW`, idempotent) |
| `POST` | `/api/updates/:id/decision` | Required | Accepts (`409 VALUE_DRIFT` guard, `RAW` cell write) or rejects a proposal |

---

## Security & Authentication (`worker/auth/`)

- **Zero-dependency Web Crypto OAuth 2.0 + PKCE (`S256`)** modeled on `bill-tracker`:
  - `bc_oauth_state`: signed short-lived cookie (`Max-Age=600`, `HttpOnly`, `SameSite=Lax`, `Secure` on HTTPS).
  - `bc_session`: signed 30-day HMAC-SHA256 cookie (`HttpOnly`, `SameSite=Lax`, `Secure` on HTTPS), automatically renewed once `iat` is ≥ 15 days old.
  - Per-request `ALLOWED_EMAILS` re-verification revokes removed accounts immediately.
  - Works under Google Advanced Protection (login requests only `openid email profile`).
  - Fail-closed outside `localhost` (`503` if auth secrets missing, `401` if unauthenticated).
- **Tightened CSRF (`isSameOriginRequest`):** On `POST`/`PUT`/`DELETE`, `Origin` must equal `url.origin` when present; if `Origin` is absent, `X-Requested-With: fetch` is required.
- **No public Sheet URLs or bank secrets in client bundle:** Public CSV URLs and Google Form endpoints have been removed from `public/index.html`.
- **Offline cache scrubbing:** Signing out or receiving `401` clears `auditFindings` and `proposedUpdates` from `localStorage` (`which_card_db_v2`) while keeping offline lookup safe only for authenticated sessions.
- **Security headers:** `public/_headers` sets CSP, `X-Content-Type-Options: nosniff`, `Referrer-Policy: strict-origin-when-cross-origin`, and `X-Frame-Options: DENY`.

---

## Observability & Troubleshooting

### Cloudflare Worker Logs & Traces
- Enabled in `wrangler.jsonc`: `observability.enabled: true`, `observability.logs.enabled: true` (`head_sampling_rate: 1`), `observability.traces.enabled: true` (`head_sampling_rate: 1`).
- Every `/api/*` response returns **`X-Request-Id`** (set from `cf-ray` or `crypto.randomUUID()`).
- Structured JSON events emitted to Workers Logs:
  - `event: "api_request"` — `requestId`, `method`, `path`, `status`, `durationMs`, `mode`, `user` (`console.error` on 5xx, `console.log` otherwise).
  - `event: "upstream_retry"` / `"upstream_error"` — `requestId`, `service`, `op`, `status`, `durationMs`, `attempt`, `totalAttempts`.
  - `event: "oauth_callback_error"` / `"oauth_callback_denied"` — reason/email without tokens or secrets.
  - `event: "api_error"` — unhandled exceptions with `requestId` and error message.
  - `event: "rate_limited"` — upstream HTTP `429` (Google Sheets / Gemini), returned as HTTP `429` with `Retry-After`, `code: "RATE_LIMITED"`, `retryAfterSeconds`, and `requestId` so the PWA displays a live countdown backoff banner.
- **Troubleshooting flow:** Capture the `X-Request-Id` from browser DevTools Network tab (or response header) and filter Cloudflare Dashboard → Workers → `bestcard` → Observability / Logs by `requestId`.

### GitHub Actions Logs (`markgendein/bestcard-sync`)
- All Python HTTP calls log via `scripts/http_retry.py`:
  - `[http] service=... op='...' attempt=1/4 status=200 duration_s=... bytes=... retries=0 outcome=ok`
  - Credentials in SimpleFIN URLs are redacted.
- `run_sync.py` logs total `duration_s`, `rules_processed`, `rules_for_review`, `rules_skipped`, `transactions_audited`, and `counts`.
- `check_card_updates.py` logs `issuer_fetch_ok`, `issuer_fetch_fail`, and `[updates] complete dry_run=... duration_s=... candidates=... added=... deduped=... superseded=... invalid=... official=... non_issuer=...`.
