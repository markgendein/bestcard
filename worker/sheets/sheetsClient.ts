import { fetchWithRetry, parseRetryAfterSeconds, UpstreamHttpError } from "../lib/http.ts";
import { getGoogleAccessToken, type GoogleAuthCredentials } from "./googleAuth.ts";

export const OVERRIDE_HEADERS = [
  "Merchant Name",
  "Keywords / Aliases",
  "Best Card",
  "Effective Rate",
  "Backup Card",
  "MCC / Category Note",
  "Linked Category",
] as const;

export const PROPOSED_UPDATE_HEADERS = [
  "Update ID",
  "Detected At",
  "Change Type",
  "Target Tab",
  "Target Key",
  "Field",
  "Current Value",
  "Proposed Value",
  "Effective Window",
  "Summary / Rationale",
  "Source Authority",
  "Source Name",
  "Source URLs",
  "Source Note",
  "Status",
  "Decided At",
  "Decided By",
] as const;

export const ALLOWED_UPDATE_TARGET_TABS = new Set([
  "Cards",
  "Category_Rules",
  "Merchant_Overrides",
]);

const PRIMARY_KEY_BY_TAB: Record<string, string> = {
  Cards: "Card Name",
  Category_Rules: "Category",
  Merchant_Overrides: "Merchant Name",
};

export interface SheetsClientConfig {
  sheetId: string;
  tabCards: string;
  tabRules: string;
  tabOverrides: string;
  tabAudit: string;
  tabProposedUpdates: string;
  tabFeedback: string;
  credentials: GoogleAuthCredentials;
  fetchFn?: typeof fetch;
  requestId?: string;
}

export interface SheetSnapshot {
  mode: "sheets";
  cards: Record<string, string>[];
  categoryRules: Record<string, string>[];
  merchantOverrides: Record<string, string>[];
  auditFindings: Record<string, string>[];
  proposedUpdates: Record<string, string>[];
}

export interface MerchantOverrideInput {
  merchantName: string;
  keywords?: string;
  bestCard: string;
  effectiveRate?: string;
  backupCard?: string;
  note?: string;
  linkedCategory?: string;
}

export interface DismissAuditInput {
  date: string;
  amount: string;
  merchant: string;
  cardUsed: string;
}

export interface DismissAuditResult {
  ok: boolean;
  httpStatus: number;
  code?: string;
  error?: string;
  alreadyDismissed?: boolean;
  rowNumber?: number;
}

export interface DecisionResult {
  ok: boolean;
  httpStatus: number;
  code?: string;
  error?: string;
  alreadyDecided?: boolean;
  updateId?: string;
  status?: string;
  expected?: string;
  actual?: string;
  targetTab?: string;
  targetKey?: string;
  field?: string;
}

interface BatchGetResponse {
  valueRanges?: Array<{
    range?: string;
    values?: string[][];
  }>;
}

interface SingleValueResponse {
  values?: string[][];
}

function escapeTabName(name: string): string {
  return `'${name.replace(/'/g, "''")}'`;
}

export function colIndexToLetter(index: number): string {
  let n = index;
  let result = "";
  while (n >= 0) {
    result = String.fromCharCode((n % 26) + 65) + result;
    n = Math.floor(n / 26) - 1;
  }
  return result;
}

export function matrixToDicts(rows: string[][] | undefined): Record<string, string>[] {
  if (!rows || rows.length < 2) return [];
  const headers = rows[0].map((h) => String(h ?? "").trim());
  const out: Record<string, string>[] = [];
  for (let i = 1; i < rows.length; i++) {
    const r = rows[i] ?? [];
    const obj: Record<string, string> = {};
    let hasValue = false;
    for (let j = 0; j < headers.length; j++) {
      const key = headers[j];
      if (!key) continue;
      const val = j < r.length && r[j] !== null && r[j] !== undefined ? String(r[j]).trim() : "";
      obj[key] = val;
      if (val) hasValue = true;
    }
    if (hasValue) out.push(obj);
  }
  return out;
}

function normalizeKey(value: string): string {
  return String(value ?? "").trim().toLowerCase();
}

export class GoogleSheetsClient {
  private readonly config: SheetsClientConfig;

  constructor(config: SheetsClientConfig) {
    this.config = config;
  }

  private get baseUrl(): string {
    return `https://sheets.googleapis.com/v4/spreadsheets/${encodeURIComponent(
      this.config.sheetId
    )}`;
  }

  private async authedFetch(
    url: string,
    op: string,
    init: RequestInit = {},
    retries = 2
  ): Promise<Response> {
    const token = await getGoogleAccessToken(this.config.credentials, {
      requestId: this.config.requestId,
      fetchFn: this.config.fetchFn,
    });
    const headers = new Headers(init.headers);
    headers.set("Authorization", `Bearer ${token}`);
    if (init.body && !headers.has("Content-Type")) {
      headers.set("Content-Type", "application/json");
    }

    const res = await fetchWithRetry(
      url,
      { ...init, headers },
      {
        service: "sheets",
        op,
        requestId: this.config.requestId,
        retries,
        retryOnStatus: true,
        fetchFn: this.config.fetchFn,
      }
    );

    if (!res.ok) {
      const body = await res.text().catch(() => "");
      const retryAfterSeconds =
        parseRetryAfterSeconds(res) ?? (res.status === 429 ? 60 : undefined);
      throw new UpstreamHttpError(
        "Google Sheets",
        res.status,
        `Google Sheets API error (${res.status}): ${body}`,
        { retryAfterSeconds, bodySnippet: body.slice(0, 240) }
      );
    }
    return res;
  }

  private async readRange(a1Range: string): Promise<string[][]> {
    const encoded = encodeURIComponent(a1Range);
    const res = await this.authedFetch(
      `${this.baseUrl}/values/${encoded}?valueRenderOption=FORMATTED_VALUE`,
      `GET ${a1Range}`
    );
    const data = (await res.json()) as SingleValueResponse;
    return data.values ?? [];
  }

  private async writeRangeRaw(a1Range: string, values: string[][]): Promise<void> {
    const encoded = encodeURIComponent(a1Range);
    await this.authedFetch(
      `${this.baseUrl}/values/${encoded}?valueInputOption=RAW`,
      `PUT ${a1Range}`,
      {
        method: "PUT",
        body: JSON.stringify({ values }),
      },
      1
    );
  }

  private async appendRowsRaw(a1Range: string, values: string[][]): Promise<void> {
    const encoded = encodeURIComponent(a1Range);
    await this.authedFetch(
      `${this.baseUrl}/values/${encoded}:append?valueInputOption=RAW&insertDataOption=INSERT_ROWS`,
      `POST append ${a1Range}`,
      {
        method: "POST",
        body: JSON.stringify({ values }),
      },
      0
    );
  }

  async readSnapshot(): Promise<SheetSnapshot> {
    const ranges = [
      `${escapeTabName(this.config.tabCards)}!A1:Z200`,
      `${escapeTabName(this.config.tabRules)}!A1:Z200`,
      `${escapeTabName(this.config.tabOverrides)}!A1:Z500`,
      `${escapeTabName(this.config.tabAudit)}!A1:Z500`,
      `${escapeTabName(this.config.tabProposedUpdates)}!A1:Q500`,
    ];

    const buildParams = (list: string[]) => {
      const p = new URLSearchParams();
      for (const r of list) p.append("ranges", r);
      p.set("valueRenderOption", "FORMATTED_VALUE");
      return p;
    };

    let valueRanges: Array<{ range?: string; values?: string[][] }> = [];
    try {
      const res = await this.authedFetch(
        `${this.baseUrl}/values:batchGet?${buildParams(ranges).toString()}`,
        "GET values:batchGet (5 tabs)"
      );
      const data = (await res.json()) as BatchGetResponse;
      valueRanges = data.valueRanges ?? [];
    } catch (err) {
      // Graceful fallback if Proposed_Updates tab is missing in a sheet
      const msg = err instanceof Error ? err.message : String(err);
      if (!/unable to parse range/i.test(msg) && !/Proposed_Updates/i.test(msg)) {
        throw err;
      }
      const res = await this.authedFetch(
        `${this.baseUrl}/values:batchGet?${buildParams(ranges.slice(0, 4)).toString()}`,
        "GET values:batchGet (4 tabs fallback)"
      );
      const data = (await res.json()) as BatchGetResponse;
      valueRanges = data.valueRanges ?? [];
    }

    const [cardsR, rulesR, overridesR, auditR, updatesR] = valueRanges;

    return {
      mode: "sheets",
      cards: matrixToDicts(cardsR?.values).filter((c) => c["Card Name"]),
      categoryRules: matrixToDicts(rulesR?.values).filter((r) => r["Category"]),
      merchantOverrides: matrixToDicts(overridesR?.values).filter((m) => m["Merchant Name"]),
      auditFindings: matrixToDicts(auditR?.values).filter((a) => a["Merchant"]),
      proposedUpdates: matrixToDicts(updatesR?.values).filter((u) => u["Update ID"]),
    };
  }

  async upsertMerchantOverride(
    input: MerchantOverrideInput
  ): Promise<{ action: "updated" | "appended"; rowNumber: number }> {
    const merchantName = input.merchantName.trim();
    const keywords = (input.keywords ?? merchantName).trim().toLowerCase();
    const bestCard = input.bestCard.trim();
    const effectiveRate = (input.effectiveRate ?? "").trim();
    const backupCard = (input.backupCard ?? "").trim();
    const note = (input.note ?? "").trim();
    const linkedCategory = (input.linkedCategory ?? "").trim();
    const rowValues = [
      merchantName,
      keywords,
      bestCard,
      effectiveRate,
      backupCard,
      note,
      linkedCategory,
    ];

    const rangeAll = `${escapeTabName(this.config.tabOverrides)}!A1:G500`;
    const rows = await this.readRange(rangeAll);
    const targetKey = normalizeKey(merchantName);
    let existingRowNum: number | null = null;
    for (let i = 1; i < rows.length; i++) {
      if (normalizeKey(rows[i]?.[0] ?? "") === targetKey) {
        existingRowNum = i + 1;
        break;
      }
    }

    if (existingRowNum !== null) {
      await this.writeRangeRaw(
        `${escapeTabName(this.config.tabOverrides)}!A${existingRowNum}:G${existingRowNum}`,
        [rowValues]
      );
      return { action: "updated", rowNumber: existingRowNum };
    }

    await this.appendRowsRaw(
      `${escapeTabName(this.config.tabOverrides)}!A1:G1`,
      [rowValues]
    );
    return { action: "appended", rowNumber: Math.max(2, rows.length + 1) };
  }

  async dismissAuditFinding(input: DismissAuditInput): Promise<DismissAuditResult> {
    const tab = escapeTabName(this.config.tabAudit);
    const rows = await this.readRange(`${tab}!A1:L500`);
    if (rows.length < 2) {
      return {
        ok: false,
        httpStatus: 404,
        code: "NOT_FOUND",
        error: "Audit finding not found.",
      };
    }

    const headers = rows[0].map((h) => String(h ?? "").trim());
    const col = (name: string) => headers.indexOf(name);
    const dateIdx = col("Date");
    const amountIdx = col("Amount");
    const merchantIdx = col("Merchant");
    const cardIdx = col("Card Used");
    const statusIdx = col("Status");
    if (dateIdx < 0 || amountIdx < 0 || merchantIdx < 0 || cardIdx < 0 || statusIdx < 0) {
      return {
        ok: false,
        httpStatus: 400,
        code: "INVALID_SCHEMA",
        error: "Audit_Findings is missing expected columns.",
      };
    }

    const tDate = normalizeKey(input.date);
    const tAmount = normalizeKey(input.amount);
    const tMerchant = normalizeKey(input.merchant);
    const tCard = normalizeKey(input.cardUsed);

    let matchRowIdx = -1;
    for (let i = 1; i < rows.length; i++) {
      const r = rows[i] ?? [];
      if (
        normalizeKey(r[dateIdx] ?? "") === tDate &&
        normalizeKey(r[amountIdx] ?? "") === tAmount &&
        normalizeKey(r[merchantIdx] ?? "") === tMerchant &&
        normalizeKey(r[cardIdx] ?? "") === tCard
      ) {
        matchRowIdx = i;
        break;
      }
    }

    if (matchRowIdx === -1) {
      return {
        ok: false,
        httpStatus: 404,
        code: "NOT_FOUND",
        error: "Audit finding not found.",
      };
    }

    const sheetRowNum = matchRowIdx + 1;
    const curStatus = String(rows[matchRowIdx]?.[statusIdx] ?? "").trim();
    if (normalizeKey(curStatus) === "dismissed") {
      return {
        ok: true,
        httpStatus: 200,
        alreadyDismissed: true,
        rowNumber: sheetRowNum,
      };
    }

    const statusColLetter = colIndexToLetter(statusIdx);
    await this.writeRangeRaw(
      `${tab}!${statusColLetter}${sheetRowNum}`,
      [["Dismissed"]]
    );
    return { ok: true, httpStatus: 200, rowNumber: sheetRowNum };
  }

  async appendFixMeFeedback(
    requestLine: string,
    detailsJson: string,
    statusLabel = ""
  ): Promise<void> {
    const timestamp = new Date().toISOString();
    await this.appendRowsRaw(
      `${escapeTabName(this.config.tabFeedback)}!A1:D1`,
      [[timestamp, requestLine, detailsJson, statusLabel]]
    );
  }

  async decideProposedUpdate(
    updateId: string,
    decision: "accept" | "reject",
    decidedBy: string,
    options: { force?: boolean } = {}
  ): Promise<DecisionResult> {
    const tab = escapeTabName(this.config.tabProposedUpdates);
    const rows = await this.readRange(`${tab}!A1:Q500`);
    if (rows.length < 2) {
      return {
        ok: false,
        httpStatus: 404,
        code: "NOT_FOUND",
        error: `Proposed update "${updateId}" not found.`,
      };
    }

    const headers = rows[0].map((h) => String(h ?? "").trim());
    const col = (name: string) => headers.indexOf(name);
    const idIdx = col("Update ID");
    const tabIdx = col("Target Tab");
    const keyIdx = col("Target Key");
    const fieldIdx = col("Field");
    const curValIdx = col("Current Value");
    const propValIdx = col("Proposed Value");
    const statusIdx = col("Status");

    let rowIdx = -1;
    for (let i = 1; i < rows.length; i++) {
      if (String(rows[i]?.[idIdx] ?? "").trim() === updateId) {
        rowIdx = i;
        break;
      }
    }
    if (rowIdx === -1) {
      return {
        ok: false,
        httpStatus: 404,
        code: "NOT_FOUND",
        error: `Proposed update "${updateId}" not found.`,
      };
    }

    const row = rows[rowIdx];
    const sheetRowNum = rowIdx + 1;
    const currentStatus = String(row[statusIdx] ?? "").trim() || "Pending";
    const statusLower = currentStatus.toLowerCase();
    const targetTab = String(row[tabIdx] ?? "").trim();
    const targetKey = String(row[keyIdx] ?? "").trim();
    const field = String(row[fieldIdx] ?? "").trim();
    const expectedCurrent = String(row[curValIdx] ?? "").trim();
    const proposedValue = String(row[propValIdx] ?? "").trim();
    const decidedAt = new Date().toISOString();

    // Idempotency & conflict handling
    if (decision === "accept" && statusLower === "applied") {
      return {
        ok: true,
        httpStatus: 200,
        alreadyDecided: true,
        updateId,
        status: "Applied",
        targetTab,
        targetKey,
        field,
      };
    }
    if (decision === "reject" && statusLower === "rejected") {
      return {
        ok: true,
        httpStatus: 200,
        alreadyDecided: true,
        updateId,
        status: "Rejected",
        targetTab,
        targetKey,
        field,
      };
    }
    if (statusLower !== "pending") {
      return {
        ok: false,
        httpStatus: 409,
        code: "ALREADY_DECIDED",
        error: `Update "${updateId}" is already marked "${currentStatus}".`,
        status: currentStatus,
      };
    }

    if (decision === "reject") {
      await this.writeRangeRaw(
        `${tab}!O${sheetRowNum}:Q${sheetRowNum}`,
        [["Rejected", decidedAt, decidedBy]]
      );
      return {
        ok: true,
        httpStatus: 200,
        updateId,
        status: "Rejected",
        targetTab,
        targetKey,
        field,
      };
    }

    // Accept flow: validate target tab whitelist & locate exact row + column
    if (!ALLOWED_UPDATE_TARGET_TABS.has(targetTab)) {
      return {
        ok: false,
        httpStatus: 400,
        code: "INVALID_TARGET_TAB",
        error: `Target tab "${targetTab}" is not allowed for updates.`,
      };
    }

    const mappedTabName =
      targetTab === "Cards"
        ? this.config.tabCards
        : targetTab === "Category_Rules"
          ? this.config.tabRules
          : this.config.tabOverrides;
    const primaryKeyHeader = PRIMARY_KEY_BY_TAB[targetTab];
    const targetRows = await this.readRange(`${escapeTabName(mappedTabName)}!A1:Z500`);
    if (targetRows.length < 1) {
      return {
        ok: false,
        httpStatus: 404,
        code: "TARGET_TAB_EMPTY",
        error: `Target tab "${targetTab}" has no header row.`,
      };
    }

    const targetHeaders = targetRows[0].map((h) => String(h ?? "").trim());
    const pkColIdx = targetHeaders.indexOf(primaryKeyHeader);
    const fieldColIdx = targetHeaders.indexOf(field);
    if (pkColIdx === -1) {
      return {
        ok: false,
        httpStatus: 400,
        code: "MISSING_PRIMARY_KEY",
        error: `Column "${primaryKeyHeader}" not found in "${targetTab}".`,
      };
    }
    if (fieldColIdx === -1) {
      return {
        ok: false,
        httpStatus: 400,
        code: "INVALID_FIELD",
        error: `Column "${field}" not found in "${targetTab}".`,
      };
    }

    let targetRowNum = -1;
    for (let i = 1; i < targetRows.length; i++) {
      if (normalizeKey(targetRows[i]?.[pkColIdx] ?? "") === normalizeKey(targetKey)) {
        targetRowNum = i + 1;
        break;
      }
    }
    if (targetRowNum === -1) {
      return {
        ok: false,
        httpStatus: 404,
        code: "TARGET_ROW_NOT_FOUND",
        error: `Row "${targetKey}" not found in "${targetTab}".`,
      };
    }

    const liveValue = String(targetRows[targetRowNum - 1]?.[fieldColIdx] ?? "").trim();

    // Drift guard: refuse overwriting if live cell diverged from proposal snapshot unless forced
    if (
      !options.force &&
      liveValue !== expectedCurrent &&
      liveValue !== proposedValue
    ) {
      return {
        ok: false,
        httpStatus: 409,
        code: "VALUE_DRIFT",
        error: `Live sheet value changed since this proposal was created.`,
        expected: expectedCurrent,
        actual: liveValue,
        targetTab,
        targetKey,
        field,
      };
    }

    if (liveValue !== proposedValue) {
      const colLetter = colIndexToLetter(fieldColIdx);
      await this.writeRangeRaw(
        `${escapeTabName(mappedTabName)}!${colLetter}${targetRowNum}`,
        [[proposedValue]]
      );
    }

    await this.writeRangeRaw(
      `${tab}!O${sheetRowNum}:Q${sheetRowNum}`,
      [["Applied", decidedAt, decidedBy]]
    );

    return {
      ok: true,
      httpStatus: 200,
      updateId,
      status: "Applied",
      targetTab,
      targetKey,
      field,
    };
  }
}
