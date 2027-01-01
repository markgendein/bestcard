# Setup & Deployment Guide — Which Card?

---

## 1. Local Development Setup

```bash
npm install
npm run secrets:sync          # hydrates .dev.vars from 1Password (.dev.vars.tpl)
# Or manually copy .dev.vars.example to .dev.vars and fill values
npm run dev                   # starts Wrangler dev server at http://localhost:8787
```

- On `http://localhost:8787`, if `GOOGLE_OAUTH_CLIENT_ID` is unset, auth bypasses automatically for local dev.
- If Google Sheets credentials are unset on `localhost`, `/api/data` returns `mode: "seed"` and the UI uses `FALLBACK_DB`.
- Never commit `.dev.vars` (it is in `.gitignore`).

---

## 2. Cloudflare Worker Secrets

| Secret | Description |
|---|---|
| `GOOGLE_SHEET_ID` | `1Bv3QU-Ufbz73ZX9ntPx3gPtH3oZMkNfCoG4IqLrQOcI` |
| `GOOGLE_SERVICE_ACCOUNT_EMAIL` | Existing Service Account email (shared as **Editor** on the Sheet) |
| `GOOGLE_SERVICE_ACCOUNT_PRIVATE_KEY` | PKCS#8 PEM private key from that Service Account JSON |
| `GOOGLE_OAUTH_CLIENT_ID` | Google OAuth 2.0 Web Client ID (can reuse `bill-tracker`'s client) |
| `GOOGLE_OAUTH_CLIENT_SECRET` | Google OAuth 2.0 Web Client Secret |
| `AUTH_SESSION_SECRET` | Random 32-byte hex string (`node -e "console.log(require('crypto').randomBytes(32).toString('hex'))"`) |
| `ALLOWED_EMAILS` | Comma-separated household Google emails (e.g. Mark & Yael) |
| `GEMINI_API_KEY` | Gemini API key (enables `POST /api/classify-merchant` AI fallback on Quick Lookup) |

### Google Cloud Console OAuth Redirect URIs
Add both URIs to your OAuth 2.0 Web Client (Authorized redirect URIs):
- `http://localhost:8787/api/auth/callback`
- `https://bestcard.markgendein.workers.dev/api/auth/callback`

### Push Secrets & Deploy Worker

```bash
npx wrangler login                      # one-time per machine
npx wrangler secret bulk .dev.vars      # uploads all 8 encrypted secrets
npm run deploy                          # runs tsc --noEmit && wrangler deploy
```

Verify production health:
```bash
curl https://bestcard.markgendein.workers.dev/api/health
```

---

## 3. Scheduled Jobs (`markgendein/bestcard-sync`)

Scheduled Python automation runs in the **private** companion repo `markgendein/bestcard-sync` so logs stay private. It checks out `markgendein/bestcard@main` at runtime (zero duplicated code).

### Required GitHub Actions Secrets (already configured in `bestcard-sync`)
- `SIMPLEFIN_ACCESS_URL` — claimed SimpleFIN Bridge Access URL
- `GOOGLE_SERVICE_ACCOUNT_JSON` — full Service Account JSON key (Editor on the Sheet)
- `GEMINI_API_KEY` — Gemini API key with Google Search grounding enabled

### Workflows
| File | Schedule (UTC) | Purpose |
|---|---|---|
| `.github/workflows/daily-sync.yml` | Daily `23 14 * * *` (~6:23 AM PT) | Processes any remaining `Form Responses 1` rows and audits last 14 days of SimpleFIN charges into `Audit_Findings`. |
| `.github/workflows/card-updates.yml` | Mon & Thu `17 15 * * 1,4` + quarter boundary days `17 15 1,2,15,16 1,4,7,10 *` | Runs `scripts/check_card_updates.py` to research issuer sites + Gemini Search grounding and append new `Pending` rows to `Proposed_Updates`. |

Templates live in `scripts/github-actions-template/` in `bestcard` and are kept identical to `bestcard-sync/.github/workflows/`.

---

## 4. Cutover & Cleanup Steps (One-Time)

1. Push changes to `markgendein/bestcard` (`main`) and `markgendein/bestcard-sync` (`main`).
2. Add the redirect URIs above in Google Cloud Console.
3. Create the `Projects/bestcard` 1Password item (or populate `.dev.vars` manually), run `npx wrangler secret bulk .dev.vars`, and run `npm run deploy`.
4. Open `https://bestcard.markgendein.workers.dev` on Windows, Android, and iPhone: sign in with Google and **Add to Home Screen** (replaces the old `markgendein.github.io/bestcard/` PWA).
5. **Unpublish legacy public CSVs** in Google Sheets (`File → Share → Publish to web → Stop publishing`) so `Audit_Findings` and `Proposed_Updates` are no longer publicly accessible.
6. Optionally trigger `card-updates.yml` manually (`workflow_dispatch`) with `dry_run: true` first to preview proposals in the Actions log, then `dry_run: false`.
