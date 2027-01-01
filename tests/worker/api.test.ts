import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { handleApiRequest, type WorkerEnv } from "../../worker/index.ts";
import {
  SESSION_COOKIE,
  SESSION_TTL_SECONDS,
} from "../../worker/auth/googleOAuth.ts";
import { signCookiePayload } from "../../worker/auth/session.ts";
import { PROPOSED_UPDATE_HEADERS } from "../../worker/sheets/sheetsClient.ts";

const TEST_SECRET = "abcdef0123456789abcdef0123456789abcdef0123456789abcdef0123456789";

function makeEnv(overrides: Partial<WorkerEnv> = {}): WorkerEnv {
  return {
    SHEET_TAB_CARDS: "Cards",
    SHEET_TAB_RULES: "Category_Rules",
    SHEET_TAB_OVERRIDES: "Merchant_Overrides",
    SHEET_TAB_AUDIT: "Audit_Findings",
    SHEET_TAB_PROPOSED_UPDATES: "Proposed_Updates",
    SHEET_TAB_FEEDBACK: "Form Responses 1",
    APP_TIMEZONE: "America/Los_Angeles",
    GOOGLE_SHEET_ID: "SHEET123",
    GOOGLE_SHEETS_ACCESS_TOKEN: "test-token",
    GOOGLE_OAUTH_CLIENT_ID: "client-id",
    GOOGLE_OAUTH_CLIENT_SECRET: "client-secret",
    AUTH_SESSION_SECRET: TEST_SECRET,
    ALLOWED_EMAILS: "mark@example.com",
    ...overrides,
  };
}

async function makeAuthCookie(email = "mark@example.com"): Promise<string> {
  const now = Math.floor(Date.now() / 1000);
  const token = await signCookiePayload(
    {
      user: { email, name: "Mark" },
      iat: now,
      exp: now + SESSION_TTL_SECONDS,
    },
    TEST_SECRET
  );
  return `${SESSION_COOKIE}=${encodeURIComponent(token)}`;
}

function makeFakeSheetsFetch(state: {
  cards: string[][];
  rules: string[][];
  overrides: string[][];
  audit: string[][];
  updates: string[][];
  feedback: string[][];
  writes: Array<{ url: string; method: string; body: unknown }>;
}): typeof fetch {
  const lookupRange = (decodedRange: string): string[][] => {
    if (decodedRange.includes("Cards")) return state.cards;
    if (decodedRange.includes("Category_Rules")) return state.rules;
    if (decodedRange.includes("Merchant_Overrides")) return state.overrides;
    if (decodedRange.includes("Audit_Findings")) return state.audit;
    if (decodedRange.includes("Proposed_Updates")) return state.updates;
    if (decodedRange.includes("Form Responses 1")) return state.feedback;
    return [];
  };

  return async (input, init) => {
    const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
    const method = (init?.method || "GET").toUpperCase();
    if (url.includes("/values:batchGet")) {
      return new Response(
        JSON.stringify({
          valueRanges: [
            { values: state.cards },
            { values: state.rules },
            { values: state.overrides },
            { values: state.audit },
            { values: state.updates },
          ],
        }),
        { status: 200, headers: { "Content-Type": "application/json" } }
      );
    }

    const rangeMatch = url.match(/\/values\/([^?:]+)/);
    const decodedRange = rangeMatch ? decodeURIComponent(rangeMatch[1]) : "";
    if (method === "GET") {
      return new Response(JSON.stringify({ values: lookupRange(decodedRange) }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }

    const bodyText = typeof init?.body === "string" ? init.body : "";
    const parsed = bodyText ? JSON.parse(bodyText) : {};
    state.writes.push({ url, method, body: parsed });
    return new Response(JSON.stringify({ updatedCells: 1 }), {
      status: 200,
      headers: { "Content-Type": "application/json" },
    });
  };
}

function makeSheetState(extraUpdates: string[][] = []) {
  return {
    cards: [
      ["Card Name", "Issuer", "Network", "Base Earn Rate", "Bonus Categories & Multipliers"],
      ["Discover It", "Discover", "Discover", "1% everywhere", "Q4 2026 old"],
    ],
    rules: [
      ["Category", "#1 Best Card", "#1 Earn Rate"],
      ["Groceries / Supermarkets", "AAA Daily Advantage", "5%"],
    ],
    overrides: [
      ["Merchant Name", "Keywords / Aliases", "Best Card", "Effective Rate", "Backup Card", "MCC / Category Note"],
      ["Costco", "costco", "AAA Daily Advantage", "3%", "Fidelity", "Visa only"],
    ],
    audit: [
      ["Date", "Amount", "Merchant", "Status"],
      ["2027-01-01", "$10.00", "CVS", "Wrong Card"],
    ],
    updates: [
      [...PROPOSED_UPDATE_HEADERS],
      ...extraUpdates,
    ],
    feedback: [["Timestamp", "Request", "Details", "Status"]],
    writes: [] as Array<{ url: string; method: string; body: unknown }>,
  };
}

describe("Worker API routes", () => {
  it("exposes /api/health with X-Request-Id and fails closed on /api/data", async () => {
    const health = await handleApiRequest(
      new Request("https://bestcard.markgendein.workers.dev/api/health"),
      makeEnv()
    );
    assert.equal(health.status, 200);
    assert.ok(health.headers.get("X-Request-Id"));
    assert.equal(health.headers.get("X-Content-Type-Options"), "nosniff");

    const unconfigured = await handleApiRequest(
      new Request("https://bestcard.markgendein.workers.dev/api/data"),
      makeEnv({ GOOGLE_OAUTH_CLIENT_ID: "" })
    );
    assert.equal(unconfigured.status, 503);

    const unauth = await handleApiRequest(
      new Request("https://bestcard.markgendein.workers.dev/api/data"),
      makeEnv()
    );
    assert.equal(unauth.status, 401);
  });

  it("returns full 5-tab snapshot on GET /api/data when authenticated", async () => {
    const state = makeSheetState([
      [
        "upd-1", "2027-01-01T12:00:00Z", "Quarterly Category", "Cards", "Discover It",
        "Bonus Categories & Multipliers", "Q4 2026 old", "Q1 2027 Grocery", "Q1 2027",
        "Updated calendar", "Official Issuer", "Discover", "https://www.discover.com/", "", "Pending", "", "",
      ],
    ]);
    const res = await handleApiRequest(
      new Request("https://bestcard.markgendein.workers.dev/api/data", {
        headers: { Cookie: await makeAuthCookie() },
      }),
      makeEnv(),
      { fetchFn: makeFakeSheetsFetch(state) }
    );
    assert.equal(res.status, 200);
    const data = (await res.json()) as Record<string, unknown[]>;
    assert.equal(data.cards.length, 1);
    assert.equal(data.proposedUpdates.length, 1);
  });

  it("rejects CSRF POST without Origin or X-Requested-With, allows valid POST /api/overrides and /api/fix-me", async () => {
    const state = makeSheetState();
    const cookie = await makeAuthCookie();

    const csrfFail = await handleApiRequest(
      new Request("https://bestcard.markgendein.workers.dev/api/overrides", {
        method: "POST",
        headers: { Cookie: cookie, "Content-Type": "application/json" },
        body: JSON.stringify({ merchantName: "Cafe", bestCard: "Chase Freedom Flex" }),
      }),
      makeEnv(),
      { fetchFn: makeFakeSheetsFetch(state) }
    );
    assert.equal(csrfFail.status, 403);

    const overrideOk = await handleApiRequest(
      new Request("https://bestcard.markgendein.workers.dev/api/overrides", {
        method: "POST",
        headers: {
          Cookie: cookie,
          "Content-Type": "application/json",
          "X-Requested-With": "fetch",
        },
        body: JSON.stringify({
          merchantName: "Ca Del Sole",
          bestCard: "Chase Freedom Flex",
          effectiveRate: "3%",
          linkedCategory: "Dining / Restaurants",
        }),
      }),
      makeEnv(),
      { fetchFn: makeFakeSheetsFetch(state) }
    );
    assert.equal(overrideOk.status, 200);
    assert.equal(state.writes.length, 1);
    assert.ok(state.writes[0].url.includes("valueInputOption=RAW"));
    assert.ok(decodeURIComponent(state.writes[0].url).includes("A1:G1"));

    const fixMeOk = await handleApiRequest(
      new Request("https://bestcard.markgendein.workers.dev/api/fix-me", {
        method: "POST",
        headers: {
          Cookie: cookie,
          "Content-Type": "application/json",
          "X-Requested-With": "fetch",
        },
        body: JSON.stringify({
          requestLine: "[FIX ME] USPS: not streaming",
          details: { type: "fix_me", feedback: "not streaming" },
        }),
      }),
      makeEnv(),
      { fetchFn: makeFakeSheetsFetch(state) }
    );
    assert.equal(fixMeOk.status, 200);
    assert.equal(state.writes.length, 2);
    assert.ok(decodeURIComponent(state.writes[1].url).includes("Form Responses 1"));
  });

  it("handles Accept (RAW exact cell), Reject, idempotency, conflict, VALUE_DRIFT, force, and invalid tab", async () => {
    const cookie = await makeAuthCookie();

    // 1. Accept writes exact cell Cards!E2 with valueInputOption=RAW
    const acceptState = makeSheetState([
      [
        "upd-acc", "2027-01-01T12:00:00Z", "Quarterly Category", "Cards", "Discover It",
        "Bonus Categories & Multipliers", "Q4 2026 old", "Q1 2027 Grocery", "Q1 2027",
        "New Q1", "Official Issuer", "Discover", "https://www.discover.com/", "", "Pending", "", "",
      ],
    ]);
    const acceptRes = await handleApiRequest(
      new Request("https://bestcard.markgendein.workers.dev/api/updates/upd-acc/decision", {
        method: "POST",
        headers: { Cookie: cookie, "Content-Type": "application/json", "X-Requested-With": "fetch" },
        body: JSON.stringify({ decision: "accept" }),
      }),
      makeEnv(),
      { fetchFn: makeFakeSheetsFetch(acceptState) }
    );
    assert.equal(acceptRes.status, 200);
    assert.equal(acceptState.writes.length, 2);
    assert.ok(decodeURIComponent(acceptState.writes[0].url).includes("'Cards'!E2"));
    assert.ok(acceptState.writes[0].url.includes("valueInputOption=RAW"));
    assert.ok(decodeURIComponent(acceptState.writes[1].url).includes("'Proposed_Updates'!O2:Q2"));

    // 2. Idempotent repeat Accept + Reject conflict (409)
    acceptState.updates[1][14] = "Applied";
    const repeatAccept = await handleApiRequest(
      new Request("https://bestcard.markgendein.workers.dev/api/updates/upd-acc/decision", {
        method: "POST",
        headers: { Cookie: cookie, "Content-Type": "application/json", "X-Requested-With": "fetch" },
        body: JSON.stringify({ decision: "accept" }),
      }),
      makeEnv(),
      { fetchFn: makeFakeSheetsFetch(acceptState) }
    );
    assert.equal(repeatAccept.status, 200);
    const repeatData = (await repeatAccept.json()) as { alreadyDecided?: boolean };
    assert.equal(repeatData.alreadyDecided, true);

    const conflictReject = await handleApiRequest(
      new Request("https://bestcard.markgendein.workers.dev/api/updates/upd-acc/decision", {
        method: "POST",
        headers: { Cookie: cookie, "Content-Type": "application/json", "X-Requested-With": "fetch" },
        body: JSON.stringify({ decision: "reject" }),
      }),
      makeEnv(),
      { fetchFn: makeFakeSheetsFetch(acceptState) }
    );
    assert.equal(conflictReject.status, 409);

    // 3. Reject marks O:Q only
    const rejectState = makeSheetState([
      [
        "upd-rej", "2027-01-01T12:00:00Z", "Earn Rate", "Cards", "Discover It",
        "Bonus Categories & Multipliers", "Q4 2026 old", "Other", "", "", "Non-Issuer", "Blog",
        "https://example.com", "Not from issuer", "Pending", "", "",
      ],
    ]);
    const rejectRes = await handleApiRequest(
      new Request("https://bestcard.markgendein.workers.dev/api/updates/upd-rej/decision", {
        method: "POST",
        headers: { Cookie: cookie, "Content-Type": "application/json", "X-Requested-With": "fetch" },
        body: JSON.stringify({ decision: "reject" }),
      }),
      makeEnv(),
      { fetchFn: makeFakeSheetsFetch(rejectState) }
    );
    assert.equal(rejectRes.status, 200);
    assert.equal(rejectState.writes.length, 1);
    assert.ok(decodeURIComponent(rejectState.writes[0].url).includes("'Proposed_Updates'!O2:Q2"));

    // 4. VALUE_DRIFT returns 409, force: true overrides
    const driftState = makeSheetState([
      [
        "upd-drift", "2027-01-01T12:00:00Z", "Quarterly Category", "Cards", "Discover It",
        "Bonus Categories & Multipliers", "STALE OLD VALUE", "Q1 2027 Grocery", "Q1 2027",
        "New Q1", "Official Issuer", "Discover", "https://www.discover.com/", "", "Pending", "", "",
      ],
    ]);
    const driftRes = await handleApiRequest(
      new Request("https://bestcard.markgendein.workers.dev/api/updates/upd-drift/decision", {
        method: "POST",
        headers: { Cookie: cookie, "Content-Type": "application/json", "X-Requested-With": "fetch" },
        body: JSON.stringify({ decision: "accept" }),
      }),
      makeEnv(),
      { fetchFn: makeFakeSheetsFetch(driftState) }
    );
    assert.equal(driftRes.status, 409);
    const driftJson = (await driftRes.json()) as { code?: string; actual?: string };
    assert.equal(driftJson.code, "VALUE_DRIFT");
    assert.equal(driftJson.actual, "Q4 2026 old");

    const forceRes = await handleApiRequest(
      new Request("https://bestcard.markgendein.workers.dev/api/updates/upd-drift/decision", {
        method: "POST",
        headers: { Cookie: cookie, "Content-Type": "application/json", "X-Requested-With": "fetch" },
        body: JSON.stringify({ decision: "accept", force: true }),
      }),
      makeEnv(),
      { fetchFn: makeFakeSheetsFetch(driftState) }
    );
    assert.equal(forceRes.status, 200);
    assert.equal(driftState.writes.length, 2);

    // 5. Invalid target tab rejected
    const badTabState = makeSheetState([
      [
        "upd-badtab", "2027-01-01T12:00:00Z", "Hack", "Audit_Findings", "CVS",
        "Status", "Wrong Card", "OK", "", "", "Non-Issuer", "Blog", "", "", "Pending", "", "",
      ],
    ]);
    const badTabRes = await handleApiRequest(
      new Request("https://bestcard.markgendein.workers.dev/api/updates/upd-badtab/decision", {
        method: "POST",
        headers: { Cookie: cookie, "Content-Type": "application/json", "X-Requested-With": "fetch" },
        body: JSON.stringify({ decision: "accept" }),
      }),
      makeEnv(),
      { fetchFn: makeFakeSheetsFetch(badTabState) }
    );
    assert.equal(badTabRes.status, 400);
  });

  it("handles POST /api/classify-merchant (503 unconfigured, grounded AI success) and POST /api/audit/dismiss", async () => {
    const cookie = await makeAuthCookie();

    // 1. 503 when GEMINI_API_KEY is unset
    const noKeyRes = await handleApiRequest(
      new Request("https://bestcard.markgendein.workers.dev/api/classify-merchant", {
        method: "POST",
        headers: { Cookie: cookie, "Content-Type": "application/json", "X-Requested-With": "fetch" },
        body: JSON.stringify({ query: "Gelsons", categories: ["Groceries / Supermarkets"] }),
      }),
      makeEnv({ GEMINI_API_KEY: "" })
    );
    assert.equal(noKeyRes.status, 503);

    // 2. Grounded Gemini response returns confidence, MCC, and source links
    const fakeGeminiFetch: typeof fetch = async () =>
      new Response(
        JSON.stringify({
          candidates: [
            {
              content: {
                parts: [
                  {
                    text: JSON.stringify({
                      merchantName: "Gelson's Markets",
                      category: "Groceries / Supermarkets",
                      mccGuess: "MCC 5411 (Grocery Stores)",
                      confidence: 95,
                      rationale: "Gelson's is a Southern California supermarket chain.",
                      sources: [{ title: "Gelson's", url: "https://www.gelsons.com" }],
                    }),
                  },
                ],
              },
              groundingMetadata: {
                webSearchQueries: ["Gelsons grocery MCC"],
                groundingChunks: [{ web: { uri: "https://www.gelsons.com", title: "Gelson's" } }],
              },
            },
          ],
        }),
        { status: 200, headers: { "Content-Type": "application/json" } }
      );

    const aiRes = await handleApiRequest(
      new Request("https://bestcard.markgendein.workers.dev/api/classify-merchant", {
        method: "POST",
        headers: { Cookie: cookie, "Content-Type": "application/json", "X-Requested-With": "fetch" },
        body: JSON.stringify({ query: "Gelsons", categories: ["Groceries / Supermarkets", "Everywhere Else (Catch-All)"] }),
      }),
      makeEnv({ GEMINI_API_KEY: "test-gemini-key" }),
      { fetchFn: fakeGeminiFetch }
    );
    assert.equal(aiRes.status, 200);
    const aiData = (await aiRes.json()) as {
      category: string;
      confidence: number;
      confidenceLevel: string;
      usedSearch: boolean;
      sources: Array<{ url: string }>;
    };
    assert.equal(aiData.category, "Groceries / Supermarkets");
    assert.equal(aiData.confidence, 95);
    assert.equal(aiData.confidenceLevel, "High");
    assert.equal(aiData.usedSearch, true);
    assert.equal(aiData.sources[0].url, "https://www.gelsons.com/");

    // 3. POST /api/audit/dismiss marks Audit_Findings!D2 = Dismissed (idempotent + 404)
    const state = makeSheetState();
    const dismissRes = await handleApiRequest(
      new Request("https://bestcard.markgendein.workers.dev/api/audit/dismiss", {
        method: "POST",
        headers: { Cookie: cookie, "Content-Type": "application/json", "X-Requested-With": "fetch" },
        body: JSON.stringify({ date: "2027-01-01", amount: "$10.00", merchant: "CVS", cardUsed: undefined }),
      }),
      makeEnv(),
      { fetchFn: makeFakeSheetsFetch(state) }
    );
    assert.equal(dismissRes.status, 400);

    const auditState = makeSheetState();
    auditState.audit = [
      ["Date", "Amount", "Merchant", "Matched Category", "Card Used", "Cardholder", "Recommended Card", "Recommended Rate", "Status", "Missed Cash Back", "Notes", "Audited At"],
      ["2026-12-27", "$10.00", "Walmart", "Walmart", "Fidelity", "Mark", "OnePay", "5%", "Wrong Card", "$0.30", "", "2026-12-31"],
    ];
    const okDismiss = await handleApiRequest(
      new Request("https://bestcard.markgendein.workers.dev/api/audit/dismiss", {
        method: "POST",
        headers: { Cookie: cookie, "Content-Type": "application/json", "X-Requested-With": "fetch" },
        body: JSON.stringify({ date: "2026-12-27", amount: "$10.00", merchant: "Walmart", cardUsed: "Fidelity" }),
      }),
      makeEnv(),
      { fetchFn: makeFakeSheetsFetch(auditState) }
    );
    assert.equal(okDismiss.status, 200);
    assert.equal(auditState.writes.length, 1);
    assert.ok(decodeURIComponent(auditState.writes[0].url).includes("'Audit_Findings'!I2"));
    assert.ok(auditState.writes[0].url.includes("valueInputOption=RAW"));

    auditState.audit[1][8] = "Dismissed";
    const repeatDismiss = await handleApiRequest(
      new Request("https://bestcard.markgendein.workers.dev/api/audit/dismiss", {
        method: "POST",
        headers: { Cookie: cookie, "Content-Type": "application/json", "X-Requested-With": "fetch" },
        body: JSON.stringify({ date: "2026-12-27", amount: "$10.00", merchant: "Walmart", cardUsed: "Fidelity" }),
      }),
      makeEnv(),
      { fetchFn: makeFakeSheetsFetch(auditState) }
    );
    assert.equal(repeatDismiss.status, 200);

    const missingDismiss = await handleApiRequest(
      new Request("https://bestcard.markgendein.workers.dev/api/audit/dismiss", {
        method: "POST",
        headers: { Cookie: cookie, "Content-Type": "application/json", "X-Requested-With": "fetch" },
        body: JSON.stringify({ date: "2026-12-27", amount: "$99.00", merchant: "Ghost", cardUsed: "Fidelity" }),
      }),
      makeEnv(),
      { fetchFn: makeFakeSheetsFetch(auditState) }
    );
    assert.equal(missingDismiss.status, 404);

    // 4. Upstream Google Sheets 429 propagates HTTP 429 + Retry-After + RATE_LIMITED
    const rateLimitedFetch: typeof fetch = async () =>
      new Response(JSON.stringify({ error: { message: "Quota exceeded" } }), {
        status: 429,
        headers: { "Content-Type": "application/json", "Retry-After": "45" },
      });
    const rlRes = await handleApiRequest(
      new Request("https://bestcard.markgendein.workers.dev/api/data", {
        headers: { Cookie: cookie },
      }),
      makeEnv(),
      { fetchFn: rateLimitedFetch }
    );
    assert.equal(rlRes.status, 429);
    assert.equal(rlRes.headers.get("Retry-After"), "45");
    const rlData = (await rlRes.json()) as {
      code?: string;
      service?: string;
      retryAfterSeconds?: number;
      requestId?: string;
    };
    assert.equal(rlData.code, "RATE_LIMITED");
    assert.equal(rlData.service, "Google Sheets");
    assert.equal(rlData.retryAfterSeconds, 45);
    assert.ok(rlData.requestId);
  });
});
