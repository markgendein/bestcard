# Which Card?

Household credit card rewards lookup, SimpleFIN transaction auditor, and card-benefits review app for **Mark** and **Yael**.

- **Production URL:** `https://bestcard.markgendein.workers.dev`
- **Stack:** Vanilla PWA (`public/`) · TypeScript Cloudflare Worker (`worker/`) · Google Sheets API v4 · GitHub Actions Python (`bestcard-sync`)
- **Auth:** Worker-native Sign in with Google (OAuth 2.0 + PKCE `S256`, 30-day sliding `HttpOnly` cookie, email allowlist)

## Features

- **Quick Lookup:** Instant deterministic lookup (overrides → category rules → merchant clues) with **Linked Category** overrides that automatically track quarterly rotations, **AI-assisted fallback** (`POST /api/classify-merchant` via Gemini Google Search with confidence score, MCC guess, source links, and one-tap **Save as Override**), active deal date guards, soft tie-breaking, and optional spoken readout (**Voice Out**).
- **Cards Browse & Filter:** Search and filter all household cards (`Mark`, `Yael`, `Visa`, `No FTF`, `$0 Fee`).
- **Audit Tab:** Reviews recent SimpleFIN credit card charges against live rules, flags actionable **Wrong Card** spend (`> $0.00`) with estimated **Missed Cash Back**, supports one-tap rule teaching, and **`✕ Dismiss`** (persisted across daily syncs).
- **Updates (`N`) Tab:** Reviews card benefit, earn rate, cap, credit, promo expiry, and quarterly rotating category updates proposed by the scheduled research agent (`scripts/check_card_updates.py`). Shows **Official Issuer** vs. **Non-Issuer Source** badges with clickable links and individual **Accept / Reject** buttons — nothing is ever auto-applied.
- **Instant Writes:** **Teach Rule**, **`🔧 Fix Me`**, and **Accept / Reject** write straight to Google Sheets via the authenticated Worker API.

## Documentation

- [Architecture & Observability](docs/architecture.md)
- [Setup, Secrets & Deployment](docs/setup.md)
- [Google Sheets Schema](docs/sheets-schema.md)
- [Reliability & Resiliency Backlog](docs/reliability-backlog.md)
- [Agent Context & Decisions](AGENTS.md)

## Quick Start (Local Development)

```bash
npm install
npm run secrets:sync          # populate .dev.vars from 1Password (.dev.vars.tpl)
# Or manually: copy .dev.vars.example .dev.vars
npm run dev                   # http://localhost:8787
```

On `localhost` with `GOOGLE_OAUTH_CLIENT_ID` unset, auth is bypassed for local convenience. Without Google Sheets credentials on `localhost`, `/api/data` returns `seed` mode and the UI uses built-in `FALLBACK_DB`. On any non-localhost host, auth always fails closed.

## Common Commands

```bash
npm run typecheck             # Type-check Worker and Worker tests
npm test                      # Run Worker + UI/logic tests via node:test
npm run test:worker           # Run Worker API/auth tests only
npm run test:ui               # Run UI/logic tests (tests/test_logic.mjs)
python -m unittest discover -s tests -v   # Run all Python tests
npm run cf-typegen            # Regenerate worker-configuration.d.ts after wrangler.jsonc changes
npm run secrets:sync          # Hydrate .dev.vars from 1Password
npx wrangler secret bulk .dev.vars        # Push local secrets to Cloudflare production
npm run deploy                # Type-check and deploy Worker to Cloudflare
```
