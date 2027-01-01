import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import vm from "node:vm";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const INDEX_PATH = path.resolve(__dirname, "..", "public", "index.html");

function createMockElement(id) {
  const classes = new Set();
  let _textContent = "";
  return {
    id,
    value: "",
    get textContent() {
      return _textContent;
    },
    set textContent(v) {
      _textContent = v == null ? "" : String(v);
    },
    innerHTML: "",
    focused: false,
    classList: {
      add: (...names) => names.forEach((n) => classes.add(n)),
      remove: (...names) => names.forEach((n) => classes.delete(n)),
      toggle: (name, force) => {
        if (force === undefined) {
          if (classes.has(name)) {
            classes.delete(name);
            return false;
          }
          classes.add(name);
          return true;
        }
        if (force) classes.add(name);
        else classes.delete(name);
        return Boolean(force);
      },
      contains: (name) => classes.has(name),
    },
    focus() {
      this.focused = true;
    },
  };
}

function loadAppContext({ fetchImpl, fixedNow } = {}) {
  const html = fs.readFileSync(INDEX_PATH, "utf8");
  const scriptMatch = html.match(/<script>([\s\S]*?)<\/script>/);
  assert.ok(scriptMatch, "Could not locate <script> block in public/index.html");

  // Strip the trailing auto-invocation so each test controls initial sync explicitly
  const scriptSource = scriptMatch[1].replace(/loadAppData\(\);\s*$/, "");

  const elements = new Map();
  for (const id of [
    "ttsToggle",
    "syncStatus",
    "signOutBtn",
    "offlineBanner",
    "appAlertBanner",
    "appAlertText",
    "authView",
    "authErrorBox",
    "mainApp",
    "tabLookup",
    "tabWallet",
    "tabAudit",
    "tabUpdates",
    "cardCount",
    "auditCount",
    "updatesCount",
    "pendingUpdatesBanner",
    "viewLookup",
    "viewWallet",
    "viewAudit",
    "viewUpdates",
    "queryInput",
    "micBtn",
    "voiceBanner",
    "resultBox",
    "walletSearch",
    "walletSummary",
    "walletList",
    "auditSummary",
    "auditList",
    "updatesSummary",
    "updatesList",
  ]) {
    elements.set(id, createMockElement(id));
  }
  elements.get("tabLookup").classList.add("active");
  elements.get("viewLookup").classList.add("active");

  const filterPills = ["ALL", "Mark", "Yael", "COSTCO", "NOFTF", "NOAF"].map((f) =>
    createMockElement(`filter-${f}`)
  );
  filterPills[0].classList.add("selected");

  const auditPills = ["WRONG", "REVIEW", "BACKUP", "ALL"].map((f) =>
    createMockElement(`audit-${f}`)
  );
  auditPills[0].classList.add("selected");

  const updatesPills = ["PENDING", "APPLIED", "REJECTED", "ALL"].map((f) =>
    createMockElement(`updates-${f}`)
  );
  updatesPills[0].classList.add("selected");

  const storage = new Map();
  const spoken = [];
  let cancelCount = 0;

  const documentMock = {
    getElementById(id) {
      if (!elements.has(id)) elements.set(id, createMockElement(id));
      return elements.get(id);
    },
    querySelectorAll(selector) {
      if (selector === "#walletFilters .pill") return filterPills;
      if (selector === "#auditFilters .pill") return auditPills;
      if (selector === "#updatesFilters .pill") return updatesPills;
      return [];
    },
  };

  const windowMock = {
    location: { search: "" },
    speechSynthesis: {
      cancel() {
        cancelCount++;
      },
      speak(utter) {
        spoken.push(utter);
      },
    },
  };

  const RealDate = Date;
  const DateShim = fixedNow
    ? class extends RealDate {
        constructor(...args) {
          if (args.length === 0) super(fixedNow.getTime());
          else super(...args);
        }
        static now() {
          return fixedNow.getTime();
        }
      }
    : RealDate;

  const context = {
    console,
    setTimeout,
    clearTimeout,
    AbortController,
    URL,
    URLSearchParams,
    structuredClone,
    Date: DateShim,
    RegExp,
    JSON,
    Promise,
    Error,
    Set,
    navigator: { onLine: true },
    document: documentMock,
    window: windowMock,
    localStorage: {
      getItem: (k) => (storage.has(k) ? storage.get(k) : null),
      setItem: (k, v) => storage.set(k, String(v)),
      removeItem: (k) => storage.delete(k),
    },
    SpeechSynthesisUtterance: class {
      constructor(text) {
        this.text = text;
        this.rate = 1;
      }
    },
    fetch:
      fetchImpl ||
      (async () => {
        throw new Error("Offline in unit test");
      }),
  };

  vm.createContext(context);
  vm.runInContext(scriptSource, context, { filename: "public/index.html" });
  context.updateCardCount();

  return {
    context,
    elements,
    filterPills,
    auditPills,
    updatesPills,
    storage,
    spoken,
    getCancelCount: () => cancelCount,
  };
}

test("parseCsv parses headers, quoted commas, escaped quotes, and CRLF", () => {
  const { context } = loadAppContext();
  const csv = 'Name,Note,Rate\r\n"Acme, Inc.","Uses ""special"" rate",5%\r\nSimple,Plain,2%\r\n';
  const rows = context.parseCsv(csv);
  assert.equal(rows.length, 2);
  assert.equal(rows[0].Name, "Acme, Inc.");
  assert.equal(rows[0].Note, 'Uses "special" rate');
  assert.equal(rows[1].Rate, "2%");
  assert.equal(context.parseCsv("OnlyHeader,Col2\n").length, 0);
});

test("cleanSpokenPhrase strips conversational prefixes and trailing punctuation", () => {
  const { context } = loadAppContext();
  assert.equal(context.cleanSpokenPhrase("Which card should I use at Ralphs?"), "Ralphs");
  assert.equal(context.cleanSpokenPhrase("What card do I use for Costco!"), "Costco");
  assert.equal(context.cleanSpokenPhrase("I'm shopping at Trader Joe's."), "Trader Joe's");
  assert.equal(context.cleanSpokenPhrase("paying at Valencia Car Wash."), "Valencia Car Wash");
});

test("Merchant Overrides take precedence for Sam's Club, Valencia Car Wash, and Linked Category Gelson's", () => {
  const { context, elements } = loadAppContext();

  context.quickQuery("Sam's Club");
  let html = elements.get("resultBox").innerHTML;
  assert.match(html, /Merchant Override/);
  assert.match(html, /Sam's Club Mastercard/);

  context.quickQuery("Valencia Car Wash");
  html = elements.get("resultBox").innerHTML;
  assert.match(html, /Merchant Override/);
  assert.match(html, /OnePay CashRewards Card/);

  context.quickQuery("Gelson's");
  html = elements.get("resultBox").innerHTML;
  assert.match(html, /Merchant Override • Linked/);
  assert.match(html, /Groceries \/ Supermarkets/);
  assert.match(html, /AAA Daily Advantage/);

  // Short alias word-boundary guard: 'bp' does not match 'webpages'
  assert.equal(context.matchesOverrideTerm("webpages", "bp"), false);
  assert.equal(context.matchesOverrideTerm("bp gas", "bp"), true);
});

test("Direct Category Rules resolve core spend categories", () => {
  const { context, elements } = loadAppContext();

  context.quickQuery("Groceries");
  assert.match(elements.get("resultBox").innerHTML, /Category Rule/);
  assert.match(elements.get("resultBox").innerHTML, /AAA Daily Advantage/);

  context.quickQuery("Gas & EV Charging");
  assert.match(elements.get("resultBox").innerHTML, /Sam's Club Mastercard/);

  context.quickQuery("Amazon.com");
  assert.match(elements.get("resultBox").innerHTML, /Amazon Prime Visa/);

  context.quickQuery("Drugstores");
  assert.match(elements.get("resultBox").innerHTML, /Chase Freedom Flex/);
});

test("Merchant-to-Category inference classifies un-overridden merchants", () => {
  const { context, elements } = loadAppContext({ fixedNow: new Date(2026, 11, 10) });

  const cases = [
    ["Ralphs", /Inferred Category/, /Groceries \/ Supermarkets/, /AAA Daily Advantage/],
    ["Chevron", /Inferred Category/, /Gas &amp; EV Charging/, /Sam's Club Mastercard/],
    ["Starbucks", /Inferred Category/, /Dining \/ Restaurants/, /Chase Freedom Flex/],
    ["Netflix", /Inferred Category/, /Streaming Services/, /Chase Sapphire Preferred/],
    ["PG&E", /Inferred Category/, /Utilities/, /Discover It/],
    ["AMC", /Inferred Category/, /Entertainment &amp; Live Events/, /Discover It/],
    ["Harbor Freight", /Inferred Category/, /Home Improvement/, /BofA Custom Cash/],
    ["Macy's", /Inferred Category/, /Department Stores/, /OnePay CashRewards Card/],
    ["Kohl\u2019s", /Inferred Category/, /Department Stores/, /OnePay CashRewards Card/],
    ["Kohl's", /Inferred Category/, /Department Stores/, /OnePay CashRewards Card/],
    ["Kohls", /Inferred Category/, /Department Stores/, /OnePay CashRewards Card/],
  ];

  for (const [query, expectedSource, expectedCat, expectedCard] of cases) {
    context.quickQuery(query);
    const html = elements.get("resultBox").innerHTML;
    assert.match(html, expectedSource, `Source mismatch for ${query}`);
    assert.match(html, expectedCat, `Category mismatch for ${query}`);
    assert.match(html, expectedCard, `Card mismatch for ${query}`);
  }

  context.quickQuery("Airbnb");
  assert.match(elements.get("resultBox").innerHTML, /Category Rule/);
  assert.match(elements.get("resultBox").innerHTML, /Chase Sapphire Preferred/);
});

test("Unknown merchant falls back to Catch-All Default with fallback badge", () => {
  const { context, elements } = loadAppContext();
  context.quickQuery("Xyzzy Unknown 999");
  const html = elements.get("resultBox").innerHTML;
  assert.match(html, /Catch-All Default/);
  assert.match(html, /inferred-pill fallback/);
  assert.match(html, /Uncategorized \/ General Spend/);
  assert.match(html, /OnePay CashRewards Card/);
});

test("All Cards tab, filter pills, and text search filter 13 household cards", () => {
  const { context, elements, filterPills } = loadAppContext();

  context.switchTab("wallet");
  assert.equal(elements.get("viewWallet").classList.contains("active"), true);
  assert.equal(elements.get("cardCount").textContent, "13");
  assert.equal(elements.get("walletSummary").textContent, "Showing 13 of 13 household cards");

  context.setWalletFilter("Yael", filterPills[2]);
  assert.equal(elements.get("walletSummary").textContent, "Showing 2 of 13 household cards");

  context.setWalletFilter("Mark", filterPills[1]);
  assert.equal(elements.get("walletSummary").textContent, "Showing 11 of 13 household cards");

  context.setWalletFilter("VISA", filterPills[3]);
  assert.equal(elements.get("walletSummary").textContent, "Showing 6 of 13 household cards");

  context.setWalletFilter("NOFTF", filterPills[4]);
  assert.equal(elements.get("walletSummary").textContent, "Showing 4 of 13 household cards");

  context.setWalletFilter("NOAF", filterPills[5]);
  assert.equal(elements.get("walletSummary").textContent, "Showing 12 of 13 household cards");

  context.setWalletFilter("ALL", filterPills[0]);
  elements.get("walletSearch").value = "Fidelity";
  context.renderWallet();
  assert.equal(elements.get("walletSummary").textContent, "Showing 1 of 13 household cards");
  assert.match(elements.get("walletList").innerHTML, /Fidelity Rewards Visa Signature/);
});

test("Voice Out toggle updates button state and speaks lookup results", () => {
  const { context, elements, spoken, getCancelCount } = loadAppContext();
  const btn = elements.get("ttsToggle");

  context.toggleTts();
  assert.equal(btn.classList.contains("active"), true);
  assert.equal(btn.textContent, "🔊 Voice Out");

  context.quickQuery("Ralphs");
  assert.equal(spoken.length, 1);
  assert.match(spoken[0].text, /Use AAA Daily Advantage/);
  assert.match(spoken[0].text, /Mark's card/);

  context.toggleTts();
  assert.equal(btn.classList.contains("active"), false);
  assert.equal(btn.textContent, "🔇 Voice Out");
  assert.ok(getCancelCount() >= 2);
});

test("loadAppData fetches authenticated /api/data, updates cache/tabs/pending banner, and clears sensitive cache on 401", async () => {
  const mockPayload = {
    mode: "sheets",
    cards: [{ "Card Name": "Test Card", Issuer: "Test Bank", Network: "Visa", "Annual Fee": "$0", Cardholder: "Mark", "Base Earn Rate": "2% everywhere" }],
    categoryRules: [{ Category: "Everywhere Else (Catch-All)", "#1 Best Card": "Test Card", "#1 Earn Rate": "2%", "#1 Key Condition / Notes": "Flat rate" }],
    merchantOverrides: [{ "Merchant Name": "Local Bakery", "Keywords / Aliases": "bakery", "Best Card": "Test Card", "Effective Rate": "2%", "Backup Card": "None", "MCC / Category Note": "Test note" }],
    auditFindings: [
      { Date: "2026-12-04", Amount: "$2.78", Merchant: "CVS", "Matched Category": "CVS Pharmacy", "Card Used": "Discover It", Cardholder: "Yael", "Recommended Card": "Chase Freedom Flex", "Recommended Rate": "3%", Status: "Wrong Card", "Missed Cash Back": "$0.06", Notes: "Use Freedom Flex", "Audited At": "2026-12-12 13:40" },
      { Date: "2026-12-11", Amount: "$18.66", Merchant: "Katsu Bar", "Matched Category": "Dining / Restaurants", "Card Used": "Discover It", Cardholder: "Yael", "Recommended Card": "Chase Freedom Flex", "Recommended Rate": "7%", Status: "Backup OK", "Missed Cash Back": "$0.37", Notes: "Used backup", "Audited At": "2026-12-12 13:40" },
    ],
    proposedUpdates: [
      { "Update ID": "upd-1", "Change Type": "Quarterly Category", "Target Tab": "Cards", "Target Key": "Discover It", Field: "Bonus Categories & Multipliers", "Current Value": "Old", "Proposed Value": "New Q1 2027", "Effective Window": "Q1 2027", "Summary / Rationale": "Calendar update", "Source Authority": "Official Issuer", "Source Name": "Discover", "Source URLs": "https://www.discover.com/", "Source Note": "", Status: "Pending" },
    ],
  };

  let authed = true;
  const { context, elements, auditPills, storage } = loadAppContext({
    fetchImpl: async (url) => {
      if (String(url).startsWith("/api/auth/session")) {
        return { ok: true, status: 200, json: async () => ({ authenticated: authed, authEnabled: true, configured: true }) };
      }
      if (String(url).startsWith("/api/data")) {
        return { ok: true, status: 200, json: async () => mockPayload };
      }
      return { ok: false, status: 404, json: async () => ({}) };
    },
  });

  await context.loadAppData();
  assert.equal(elements.get("syncStatus").textContent, "Live Sheet");
  assert.equal(elements.get("cardCount").textContent, "1");
  assert.equal(elements.get("auditCount").textContent, "1");
  assert.equal(elements.get("updatesCount").textContent, "1");
  assert.equal(elements.get("pendingUpdatesBanner").classList.contains("show"), true);
  assert.match(elements.get("pendingUpdatesBanner").textContent, /1 card update ready to review/);
  assert.ok(storage.has("which_card_db_v2"));

  context.quickQuery("Local Bakery");
  assert.match(elements.get("resultBox").innerHTML, /Test Card/);

  context.switchTab("audit");
  assert.equal(elements.get("viewAudit").classList.contains("active"), true);
  assert.match(elements.get("auditSummary").textContent, /Showing 1 of 2 audited charges/);
  assert.match(elements.get("auditSummary").textContent, /Missed: \$0\.06/);
  assert.match(elements.get("auditList").innerHTML, /CVS/);
  assert.match(elements.get("auditList").innerHTML, /Cash back difference: \$0\.06/);

  context.setAuditFilter("BACKUP", auditPills[2]);
  assert.match(elements.get("auditSummary").textContent, /Showing 1 of 2 audited charges/);
  assert.match(elements.get("auditList").innerHTML, /Katsu Bar/);

  context.setAuditFilter("ALL", auditPills[3]);
  assert.match(elements.get("auditSummary").textContent, /Showing 2 of 2 audited charges/);

  // Unauthenticated session clears sensitive cached audit & proposal data
  authed = false;
  await context.loadAppData();
  const cachedAfter = JSON.parse(storage.get("which_card_db_v2"));
  assert.equal(cachedAfter.auditFindings.length, 0);
  assert.equal(cachedAfter.proposedUpdates.length, 0);
  assert.equal(elements.get("authView").classList.contains("hidden"), false);
  assert.equal(elements.get("mainApp").classList.contains("hidden"), true);
});

test("Teach Exception parses natural language, posts to /api/overrides, and persists local override", async () => {
  const fetchCalls = [];
  const { context, elements, storage } = loadAppContext({
    fetchImpl: async (url, opts) => {
      fetchCalls.push({ url, opts });
      if (String(url).startsWith("/api/overrides")) {
        return { ok: true, status: 200, json: async () => ({ ok: true, persisted: true, action: "appended" }) };
      }
      if (String(url).startsWith("/api/auth/session")) {
        return { ok: true, status: 200, json: async () => ({ authenticated: true, authEnabled: true }) };
      }
      return { ok: true, status: 200, json: async () => ({ mode: "seed", cards: [] }) };
    },
  });

  // Say "Ca Del Sole is a restaurant"
  context.quickQuery("Ca Del Sole is a restaurant");
  const proposalHtml = elements.get("resultBox").innerHTML;
  assert.match(proposalHtml, /Teach Exception/);
  assert.match(proposalHtml, /Ca Del Sole/);
  assert.match(proposalHtml, /Dining \/ Restaurants/);
  assert.match(proposalHtml, /Chase Freedom Flex/);
  assert.match(proposalHtml, /Save to Sheet/);

  // Confirm saving locally + POST to /api/overrides with X-Requested-With: fetch
  await context.confirmTeachRule(true);
  assert.ok(storage.has("which_card_local_overrides_v1"));
  assert.equal(fetchCalls[0].url, "/api/overrides");
  assert.equal(fetchCalls[0].opts.method, "POST");
  assert.equal(fetchCalls[0].opts.headers["X-Requested-With"], "fetch");
  const body = JSON.parse(fetchCalls[0].opts.body);
  assert.equal(body.merchantName, "Ca Del Sole");
  assert.equal(body.bestCard, "Chase Freedom Flex");
  assert.match(elements.get("resultBox").innerHTML, /Exception Saved/);

  // Subsequent lookup for "Ca Del Sole" resolves immediately via local linked override
  context.quickQuery("Ca Del Sole");
  const lookupHtml = elements.get("resultBox").innerHTML;
  assert.match(lookupHtml, /Merchant Override \(Local • Linked\)/);
  assert.match(lookupHtml, /Chase Freedom Flex/);

  // Explicit card rule: "Use AAA Daily Advantage at Local Market"
  const cardProposal = context.parseExceptionRule("Use AAA Daily Advantage at Local Market");
  assert.equal(cardProposal.merchantName, "Local Market");
  assert.equal(cardProposal.bestCard, "AAA Daily Advantage");
  assert.equal(cardProposal.resolved, true);

  // Conversational question should NOT trigger exception mode
  assert.equal(context.parseExceptionRule("What card is best at Ralphs?"), null);
});

test("Date-window guard hides future deals until start date and flips expired promos", () => {
  const { context } = loadAppContext();

  const futureRule = {
    Category: "Department Stores",
    "#1 Best Card": "Discover It",
    "#1 Earn Rate": "5% (Q1 2027: Jan 1 - Mar 31)",
    "#1 Key Condition / Notes": "Q1 2027 only",
    "#2 Best Card": "OnePay CashRewards Card",
    "#2 Earn Rate": "3% through Jan 31, 2027",
    "#2 Key Condition / Notes": "Active fallback",
    "Watch-Out": "",
  };

  // In Dec 2026: Q1 2027 deal has not started yet -> promote #2
  const decPick = context.resolveActiveRuleCard(futureRule, new Date(2026, 11, 13));
  assert.equal(decPick.bestCard, "OnePay CashRewards Card");
  assert.match(decPick.notes, /starts Q1 2027/);

  // In Jan 2027: Q1 2027 deal is active -> show #1
  const janPick = context.resolveActiveRuleCard(futureRule, new Date(2027, 0, 15));
  assert.equal(janPick.bestCard, "Discover It");

  // Catch-All OnePay promo expires Jan 31, 2027 -> flips to preferred 2% card (Fidelity Pref #1 over Citi Double Pref #2)
  const catchAllRule = {
    Category: "Everywhere Else (Catch-All)",
    "#1 Best Card": "OnePay CashRewards Card",
    "#1 Earn Rate": "3% through Jan 31, 2027",
    "#2 Best Card": "Citi Double Cash / Fidelity Rewards Visa Signature",
    "#2 Earn Rate": "2%",
  };
  assert.equal(context.resolveActiveRuleCard(catchAllRule, new Date(2027, 0, 15)).bestCard, "OnePay CashRewards Card");
  assert.equal(context.resolveActiveRuleCard(catchAllRule, new Date(2027, 1, 5)).bestCard, "Fidelity Rewards Visa Signature");

  // Direct #1 vs #2 tie: Fidelity (Pref #1) beats Citi Double Cash (Pref #2) at 2%
  const tiedRule = {
    Category: "Flat 2% Tie",
    "#1 Best Card": "Citi Double Cash",
    "#1 Earn Rate": "2%",
    "#2 Best Card": "Fidelity Rewards Visa Signature",
    "#2 Earn Rate": "2%",
  };
  const tiePick = context.resolveActiveRuleCard(tiedRule, new Date(2026, 11, 13));
  assert.equal(tiePick.bestCard, "Fidelity Rewards Visa Signature");
  assert.match(tiePick.notes, /Tie-breaker: preferred card/);

  // Hybrid ongoing rate stays active after Q4 ends
  const diningRule = {
    Category: "Dining / Restaurants",
    "#1 Best Card": "Chase Freedom Flex",
    "#1 Earn Rate": "7% (Q4 2026 stacked) / 3% ongoing",
    "#2 Best Card": "Sam's Club Mastercard",
    "#2 Earn Rate": "3%",
  };
  assert.equal(context.resolveActiveRuleCard(diningRule, new Date(2027, 1, 5)).bestCard, "Chase Freedom Flex");
});

test("Generic stopwords like 'service' do not misclassify US Postal Service as Streaming", () => {
  const { context, elements } = loadAppContext();
  context.quickQuery("US Postal Service");
  const html = elements.get("resultBox").innerHTML;
  assert.match(html, /Catch-All Default/);
  assert.match(html, /OnePay CashRewards Card/);
  assert.doesNotMatch(html, /Streaming Services/);
});

test("Fix Me button submits structured feedback to /api/fix-me and supports both logic bugs and overrides", async () => {
  const fetchCalls = [];
  const { context, elements, storage } = loadAppContext({
    fetchImpl: async (url, opts) => {
      fetchCalls.push({ url, opts });
      if (String(url).startsWith("/api/fix-me")) {
        return { ok: true, status: 200, json: async () => ({ ok: true, persisted: true, overrideApplied: true }) };
      }
      if (String(url).startsWith("/api/auth/session")) {
        return { ok: true, status: 200, json: async () => ({ authenticated: true, authEnabled: true }) };
      }
      return { ok: true, status: 200, json: async () => ({ mode: "seed", cards: [] }) };
    },
  });

  context.quickQuery("US Postal Service");
  assert.match(elements.get("resultBox").innerHTML, /Fix Me/);

  context.openFixMeForm();
  assert.match(elements.get("fixMePanel").innerHTML, /fixMeInput/);

  // Case 1: Matching-logic feedback (not an override)
  elements.get("fixMeInput").value = "US Postal Service should not match streaming";
  await context.submitFixMeFeedback();
  const fixMeCall1 = fetchCalls.find((c) => c.url === "/api/fix-me");
  assert.ok(fixMeCall1);
  const body1 = JSON.parse(fixMeCall1.opts.body);
  assert.match(body1.requestLine, /^\[FIX ME\] US Postal Service:/);
  assert.equal(body1.details.type, "fix_me");
  assert.equal(body1.suggestedOverride, null);
  assert.match(elements.get("fixMePanel").innerHTML, /Feedback Sent/);

  // Case 2: Direct override via Fix Me ("Wrong category — this is a grocery store") binds to query
  context.quickQuery("Bistro Unknown");
  context.openFixMeForm();
  elements.get("fixMeInput").value = "Wrong category — this is a restaurant";
  await context.submitFixMeFeedback();
  const fixMeCall2 = fetchCalls.find((c) => c.url === "/api/fix-me" && JSON.parse(c.opts.body).details.query === "Bistro Unknown");
  assert.ok(fixMeCall2);
  const body2 = JSON.parse(fixMeCall2.opts.body);
  assert.equal(body2.suggestedOverride.merchantName, "Bistro Unknown");
  assert.equal(body2.suggestedOverride.bestCard, "Chase Freedom Flex");
  assert.equal(body2.suggestedOverride.linkedCategory, "Dining / Restaurants");
  assert.ok(storage.has("which_card_local_overrides_v1"));
});

test("Quick Lookup falls back to AI classification with confidence score, Google Search label, and Save as Override", async () => {
  const calls = [];
  const { context, elements } = loadAppContext({
    fetchImpl: async (url, opts) => {
      const u = String(url);
      calls.push({ u, opts });
      if (u === "/api/classify-merchant") {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            ok: true,
            merchantName: "Bristol Farms",
            category: "Groceries / Supermarkets",
            mccGuess: "MCC 5411 (Grocery Stores)",
            confidence: 92,
            confidenceLevel: "High",
            rationale: "Bristol Farms is a Southern California gourmet grocery chain.",
            usedSearch: true,
            sources: [{ title: "Bristol Farms", url: "https://www.bristolfarms.com" }],
          }),
        };
      }
      if (u === "/api/overrides") {
        return { ok: true, status: 200, json: async () => ({ ok: true, persisted: true, action: "appended" }) };
      }
      return { ok: true, status: 200, json: async () => ({ authenticated: true, mode: "seed", cards: [] }) };
    },
  });

  context.quickQuery("Bristol Farms");
  await new Promise((r) => setTimeout(r, 20));
  const html = elements.get("resultBox").innerHTML;
  assert.match(html, /AI Assessment • Google Search/);
  assert.match(html, /Non-deterministic • Google Search/);
  assert.match(html, /High confidence \(92%\)/);
  assert.match(html, /MCC 5411/);
  assert.match(html, /AAA Daily Advantage/);
  assert.match(html, /Save as Override/);

  await context.saveAiAssessmentOverride();
  const saveCall = calls.find((c) => c.u === "/api/overrides");
  assert.ok(saveCall);
  const saveBody = JSON.parse(saveCall.opts.body);
  assert.equal(saveBody.merchantName, "Bristol Farms");
  assert.equal(saveBody.linkedCategory, "Groceries / Supermarkets");
});

test("Audit tab hides $0.00 Wrong Card rows and dismissAuditItem persists via /api/audit/dismiss", async () => {
  const { context, elements } = loadAppContext({
    fetchImpl: async (url) => {
      const u = String(url);
      if (u.startsWith("/api/auth/session")) {
        return { ok: true, status: 200, json: async () => ({ authenticated: true, authEnabled: true }) };
      }
      if (u.startsWith("/api/data")) {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            mode: "sheets",
            cards: [{ "Card Name": "Fidelity Rewards Visa Signature", Cardholder: "Mark", Network: "Visa" }],
            categoryRules: [],
            merchantOverrides: [],
            proposedUpdates: [],
            auditFindings: [
              { Date: "2026-12-27", Amount: "$180.68", Merchant: "Lowe's", "Card Used": "Citi Custom Cash", Status: "Wrong Card", "Missed Cash Back": "$0.00" },
              { Date: "2026-12-27", Amount: "$12.05", Merchant: "Walmart", "Card Used": "Fidelity", Status: "Wrong Card", "Missed Cash Back": "$0.36" },
            ],
          }),
        };
      }
      if (u === "/api/audit/dismiss") {
        return { ok: true, status: 200, json: async () => ({ ok: true, persisted: true }) };
      }
      return { ok: false, status: 404, json: async () => ({}) };
    },
  });

  await context.loadAppData();
  // Only Walmart ($0.36) counts as actionable Wrong Card; Lowe's ($0.00) is hidden
  assert.equal(elements.get("auditCount").textContent, "1");
  context.switchTab("audit");
  assert.match(elements.get("auditList").innerHTML, /Walmart/);
  assert.doesNotMatch(elements.get("auditList").innerHTML, /Lowe's/);
  assert.match(elements.get("auditList").innerHTML, /Dismiss/);

  await context.dismissAuditItem(1);
  assert.equal(elements.get("auditCount").textContent, "0");
});

test("Updates tab renders Official Issuer vs Non-Issuer warnings, filters unsafe URLs, and handles Accept/Reject/VALUE_DRIFT", async () => {
  const decisions = [];
  let driftOnce = true;
  let updatesState = [
    {
      "Update ID": "upd-official",
      "Change Type": "Quarterly Category",
      "Target Tab": "Cards",
      "Target Key": "Discover It",
      Field: "Bonus Categories & Multipliers",
      "Current Value": "Old",
      "Proposed Value": "Q1 2027 Grocery",
      "Effective Window": "Q1 2027",
      "Summary / Rationale": "Official Discover Q1",
      "Source Authority": "Official Issuer",
      "Source Name": "Discover",
      "Source URLs": "https://www.discover.com/calendar\njavascript:alert(1)",
      "Source Note": "",
      Status: "Pending",
    },
    {
      "Update ID": "upd-blog",
      "Change Type": "Earn Rate",
      "Target Tab": "Cards",
      "Target Key": "Amex Blue Cash Everyday",
      Field: "Annual Credits",
      "Current Value": "None",
      "Proposed Value": "$84 Disney credit",
      "Effective Window": "Ongoing",
      "Summary / Rationale": "Reported by blog",
      "Source Authority": "Non-Issuer",
      "Source Name": "Doctor of Credit",
      "Source URLs": "https://www.doctorofcredit.com/",
      "Source Note": "Third-party source only",
      Status: "Pending",
    },
  ];
  const { context, elements } = loadAppContext({
    fetchImpl: async (url, opts) => {
      const u = String(url);
      if (u.startsWith("/api/updates/upd-official/decision")) {
        const body = JSON.parse(opts.body);
        decisions.push({ u, body });
        if (driftOnce) {
          driftOnce = false;
          return { ok: false, status: 409, json: async () => ({ code: "VALUE_DRIFT", expected: "Old", actual: "Edited" }) };
        }
        updatesState = updatesState.map((row) =>
          row["Update ID"] === "upd-official" ? { ...row, Status: "Applied" } : row
        );
        return { ok: true, status: 200, json: async () => ({ ok: true, status: "Applied" }) };
      }
      if (u.startsWith("/api/updates/upd-blog/decision")) {
        const body = JSON.parse(opts.body);
        decisions.push({ u, body });
        updatesState = updatesState.map((row) =>
          row["Update ID"] === "upd-blog" ? { ...row, Status: "Rejected" } : row
        );
        return { ok: true, status: 200, json: async () => ({ ok: true, status: "Rejected" }) };
      }
      if (u.startsWith("/api/auth/session")) {
        return { ok: true, status: 200, json: async () => ({ authenticated: true, authEnabled: true }) };
      }
      if (u.startsWith("/api/data")) {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            mode: "sheets",
            cards: [{ "Card Name": "Discover It", Cardholder: "Yael", Network: "Discover" }],
            categoryRules: [],
            merchantOverrides: [],
            auditFindings: [],
            proposedUpdates: updatesState,
          }),
        };
      }
      return { ok: false, status: 404, json: async () => ({}) };
    },
  });

  await context.loadAppData();
  context.switchTab("updates");
  const html = elements.get("updatesList").innerHTML;
  assert.match(html, /Official Issuer/);
  assert.match(html, /Non-Issuer Source/);
  assert.match(html, /Third-party source only/);
  assert.match(html, /https:\/\/www\.discover\.com\/calendar/);
  assert.doesNotMatch(html, /javascript:alert/);

  // First accept hits VALUE_DRIFT (409) -> shows drift box + Force Apply
  await context.decideUpdate("upd-official", "accept", false);
  assert.match(elements.get("updatesList").innerHTML, /Value changed in Sheet/);
  assert.match(elements.get("updatesList").innerHTML, /Force Apply/);

  // Force apply succeeds
  await context.decideUpdate("upd-official", "accept", true);
  assert.equal(decisions[1].body.force, true);
  assert.equal(elements.get("updatesCount").textContent, "1");

  // Reject blog proposal
  await context.decideUpdate("upd-blog", "reject", false);
  assert.equal(decisions[2].body.decision, "reject");
  assert.equal(elements.get("updatesCount").textContent, "0");
});

test("decideUpdate preserves TARGET_ROW_NOT_FOUND and 429 RATE_LIMITED backoff messages after render", async () => {
  const { context, elements } = loadAppContext({
    fetchImpl: async (url) => {
      const u = String(url);
      if (u.startsWith("/api/updates/upd-stale/decision")) {
        return {
          ok: false,
          status: 404,
          headers: { get: (k) => (k === "X-Request-Id" ? "req-404" : null) },
          json: async () => ({ code: "TARGET_ROW_NOT_FOUND", error: 'Row "Old Name" not found in "Merchant_Overrides".' }),
        };
      }
      if (u.startsWith("/api/updates/upd-429/decision")) {
        return {
          ok: false,
          status: 429,
          headers: { get: (k) => (k === "Retry-After" ? "60" : null) },
          json: async () => ({ code: "RATE_LIMITED", error: "Rate limit reached for Google Sheets.", retryAfterSeconds: 60 }),
        };
      }
      if (u.startsWith("/api/auth/session")) {
        return { ok: true, status: 200, json: async () => ({ authenticated: true, authEnabled: true }) };
      }
      if (u.startsWith("/api/data")) {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            mode: "sheets",
            cards: [{ "Card Name": "Discover It", Cardholder: "Yael", Network: "Discover" }],
            categoryRules: [],
            merchantOverrides: [],
            auditFindings: [],
            proposedUpdates: [
              { "Update ID": "upd-stale", "Target Tab": "Merchant_Overrides", "Target Key": "Old Name", Field: "Effective Rate", "Current Value": "a", "Proposed Value": "b", "Source Authority": "Official Issuer", Status: "Pending" },
              { "Update ID": "upd-429", "Target Tab": "Cards", "Target Key": "Discover It", Field: "Notes", "Current Value": "a", "Proposed Value": "b", "Source Authority": "Official Issuer", Status: "Pending" },
            ],
          }),
        };
      }
      return { ok: false, status: 404, json: async () => ({}) };
    },
  });

  await context.loadAppData();
  context.switchTab("updates");

  await context.decideUpdate("upd-stale", "accept", false);
  assert.match(elements.get("updatesList").innerHTML, /renamed or deleted/);
  assert.match(elements.get("updatesList").innerHTML, /req-404/);
  assert.equal(elements.get("appAlertBanner").classList.contains("show"), true);
  assert.match(elements.get("appAlertText").textContent, /renamed or deleted/);

  await context.decideUpdate("upd-429", "accept", false);
  assert.match(elements.get("updatesList").innerHTML, /Wait ~60s/);
  assert.equal(elements.get("appAlertBanner").classList.contains("ratelimit"), true);
  assert.match(elements.get("appAlertText").textContent, /wait ~60s/);
});
