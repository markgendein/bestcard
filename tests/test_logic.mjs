import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import vm from "node:vm";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const INDEX_PATH = path.resolve(__dirname, "..", "index.html");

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

function loadAppContext({ fetchImpl } = {}) {
  const html = fs.readFileSync(INDEX_PATH, "utf8");
  const scriptMatch = html.match(/<script>([\s\S]*?)<\/script>/);
  assert.ok(scriptMatch, "Could not locate <script> block in index.html");

  // Strip the trailing auto-invocation so each test controls initial sync explicitly
  const scriptSource = scriptMatch[1].replace(/loadPublishedSheetData\(\);\s*$/, "");

  const elements = new Map();
  for (const id of [
    "ttsToggle",
    "syncStatus",
    "tabLookup",
    "tabWallet",
    "tabAudit",
    "cardCount",
    "auditCount",
    "viewLookup",
    "viewWallet",
    "viewAudit",
    "queryInput",
    "micBtn",
    "voiceBanner",
    "resultBox",
    "walletSearch",
    "walletSummary",
    "walletList",
    "auditSummary",
    "auditList",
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
      return [];
    },
  };

  const windowMock = {
    speechSynthesis: {
      cancel() {
        cancelCount++;
      },
      speak(utter) {
        spoken.push(utter);
      },
    },
  };

  const context = {
    console,
    setTimeout,
    clearTimeout,
    AbortController,
    URLSearchParams,
    structuredClone,
    Date,
    RegExp,
    JSON,
    Promise,
    Error,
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
  vm.runInContext(scriptSource, context, { filename: "index.html" });
  context.updateCardCount();

  return { context, elements, filterPills, auditPills, storage, spoken, getCancelCount: () => cancelCount };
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

test("Merchant Overrides take precedence for Costco and Valencia Car Wash", () => {
  const { context, elements } = loadAppContext();

  context.quickQuery("Costco");
  let html = elements.get("resultBox").innerHTML;
  assert.match(html, /Merchant Override/);
  assert.match(html, /AAA Daily Advantage/);

  context.quickQuery("Valencia Car Wash");
  html = elements.get("resultBox").innerHTML;
  assert.match(html, /Merchant Override/);
  assert.match(html, /OnePay CashRewards Card/);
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
  const { context, elements } = loadAppContext();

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

  context.setWalletFilter("COSTCO", filterPills[3]);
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

test("loadPublishedSheetData updates DB, cache, audit tab, and status on live CSV fetch", async () => {
  const mockCsvs = [
    "Card Name,Issuer,Network,Annual Fee,Cardholder,Base Earn Rate\nTest Card,Test Bank,Visa,$0,Mark,2% everywhere\n",
    "Category,#1 Best Card,#1 Earn Rate,#1 Key Condition / Notes,#2 Best Card,#2 Earn Rate,Watch-Out\nEverywhere Else (Catch-All),Test Card,2%,Flat rate,,,\n",
    "Merchant Name,Keywords / Aliases,Best Card,Effective Rate,Backup Card,MCC / Category Note\nLocal Bakery,bakery,Test Card,2%,None,Test note\n",
    "Date,Amount,Merchant,Matched Category,Card Used,Cardholder,Recommended Card,Recommended Rate,Status,Missed Cash Back,Notes,Audited At\n2026-12-04,$2.78,CVS,CVS Pharmacy,Discover It,Yael,Chase Freedom Flex,3%,Wrong Card,$0.06,Use Freedom Flex,2026-12-12 13:40\n2026-12-11,$18.66,Katsu Bar,Dining / Restaurants,Discover It,Yael,Chase Freedom Flex,7%,Backup OK,$0.37,Used backup,2026-12-12 13:40\n",
  ];
  let call = 0;
  const { context, elements, auditPills, storage } = loadAppContext({
    fetchImpl: async () => ({
      ok: true,
      text: async () => mockCsvs[call++] || "",
    }),
  });

  await context.loadPublishedSheetData();
  assert.equal(elements.get("syncStatus").textContent, "Live Sheet");
  assert.equal(elements.get("cardCount").textContent, "1");
  assert.equal(elements.get("auditCount").textContent, "1");
  assert.ok(storage.has("which_card_db_v1"));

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
});

test("Teach Exception parses natural language, submits silently to Google Form, and persists local override", async () => {
  const fetchCalls = [];
  const { context, elements, storage } = loadAppContext({
    fetchImpl: async (url, opts) => {
      fetchCalls.push({ url, opts });
      return { ok: true, text: async () => "" };
    },
  });

  // Say "Ca Del Sole is a restaurant"
  context.quickQuery("Ca Del Sole is a restaurant");
  const proposalHtml = elements.get("resultBox").innerHTML;
  assert.match(proposalHtml, /Teach Exception/);
  assert.match(proposalHtml, /Ca Del Sole/);
  assert.match(proposalHtml, /Dining \/ Restaurants/);
  assert.match(proposalHtml, /Chase Freedom Flex/);
  assert.match(proposalHtml, /Save &amp; Send to Sheet/);

  // Confirm saving locally + silent POST to Google Form
  await context.confirmTeachRule(true);
  assert.ok(storage.has("which_card_local_overrides_v1"));
  assert.equal(fetchCalls.length, 1);
  assert.match(fetchCalls[0].url, /docs\.google\.com\/forms\/d\/e\/.*\/formResponse$/);
  assert.equal(fetchCalls[0].opts.method, "POST");
  assert.equal(fetchCalls[0].opts.mode, "no-cors");
  assert.equal(fetchCalls[0].opts.body.get("entry.801428385"), "Ca Del Sole is a restaurant");
  assert.match(fetchCalls[0].opts.body.get("entry.1436485248"), /Chase Freedom Flex/);
  assert.match(elements.get("resultBox").innerHTML, /Exception Queued/);

  // Subsequent lookup for "Ca Del Sole" resolves immediately via local override
  context.quickQuery("Ca Del Sole");
  const lookupHtml = elements.get("resultBox").innerHTML;
  assert.match(lookupHtml, /Merchant Override \(Local\)/);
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

test("Fix Me button submits structured feedback and supports both logic bugs and overrides", async () => {
  const fetchCalls = [];
  const { context, elements, storage } = loadAppContext({
    fetchImpl: async (url, opts) => {
      fetchCalls.push({ url, opts });
      return { ok: true, text: async () => "" };
    },
  });

  context.quickQuery("US Postal Service");
  assert.match(elements.get("resultBox").innerHTML, /Fix Me/);

  context.openFixMeForm();
  assert.match(elements.get("fixMePanel").innerHTML, /fixMeInput/);

  // Case 1: Matching-logic feedback (not an override)
  elements.get("fixMeInput").value = "US Postal Service should not match streaming";
  await context.submitFixMeFeedback();
  assert.equal(fetchCalls.length, 1);
  assert.match(fetchCalls[0].opts.body.get("entry.801428385"), /^\[FIX ME\] US Postal Service:/);
  const details1 = JSON.parse(fetchCalls[0].opts.body.get("entry.1436485248"));
  assert.equal(details1.type, "fix_me");
  assert.equal(details1.suggestedOverride, null);
  assert.match(elements.get("fixMePanel").innerHTML, /Feedback Sent/);

  // Case 2: Direct override via Fix Me ("is a restaurant")
  context.quickQuery("Bistro Unknown");
  context.openFixMeForm();
  elements.get("fixMeInput").value = "is a restaurant";
  await context.submitFixMeFeedback();
  assert.equal(fetchCalls.length, 2);
  const details2 = JSON.parse(fetchCalls[1].opts.body.get("entry.1436485248"));
  assert.equal(details2.suggestedOverride.merchantName, "Bistro Unknown");
  assert.equal(details2.suggestedOverride.bestCard, "Chase Freedom Flex");
  assert.ok(storage.has("which_card_local_overrides_v1"));
});
