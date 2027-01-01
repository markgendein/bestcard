import {
  createLoginRedirect,
  createLogoutResponse,
  getAuthConfigState,
  getSessionFromRequest,
  handleOAuthCallback,
  type GoogleAuthConfig,
} from "./auth/googleOAuth.ts";
import { isSameOriginRequest } from "./auth/session.ts";
import { classifyMerchantWithGemini } from "./lib/classifyMerchant.ts";
import { UpstreamHttpError } from "./lib/http.ts";
import {
  GoogleSheetsClient,
  type MerchantOverrideInput,
} from "./sheets/sheetsClient.ts";

export interface OptionalSecrets {
  GOOGLE_SHEET_ID?: string;
  GOOGLE_SERVICE_ACCOUNT_EMAIL?: string;
  GOOGLE_SERVICE_ACCOUNT_PRIVATE_KEY?: string;
  GOOGLE_SHEETS_ACCESS_TOKEN?: string;
  GOOGLE_OAUTH_CLIENT_ID?: string;
  GOOGLE_OAUTH_CLIENT_SECRET?: string;
  AUTH_SESSION_SECRET?: string;
  ALLOWED_EMAILS?: string;
  GEMINI_API_KEY?: string;
}

export type WorkerEnv = Env & OptionalSecrets;

interface CreateOverridePayload {
  merchantName?: string;
  keywords?: string;
  bestCard?: string;
  effectiveRate?: string;
  backupCard?: string;
  note?: string;
  linkedCategory?: string;
}

interface ClassifyMerchantPayload {
  query?: string;
  categories?: string[];
}

interface DismissAuditPayload {
  date?: string;
  amount?: string;
  merchant?: string;
  cardUsed?: string;
}

interface CreateFixMePayload {
  requestLine?: string;
  details?: Record<string, unknown> | string;
  suggestedOverride?: CreateOverridePayload | null;
}

interface DecisionPayload {
  decision?: string;
  force?: boolean;
}

function withStandardHeaders(
  response: Response,
  requestId: string,
  refreshedCookie?: string
): Response {
  const headers = new Headers(response.headers);
  headers.set("X-Request-Id", requestId);
  headers.set("X-Content-Type-Options", "nosniff");
  headers.set("Referrer-Policy", "strict-origin-when-cross-origin");
  if (!headers.has("Cache-Control")) {
    headers.set("Cache-Control", "no-store");
  }
  if (refreshedCookie) {
    headers.append("Set-Cookie", refreshedCookie);
  }
  return new Response(response.body, {
    status: response.status,
    statusText: response.statusText,
    headers,
  });
}

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: {
      "Content-Type": "application/json",
      "Cache-Control": "no-store",
    },
  });
}

function createSheetsClient(
  env: WorkerEnv,
  requestId: string,
  fetchFn?: typeof fetch
): GoogleSheetsClient | null {
  const sheetId = env.GOOGLE_SHEET_ID?.trim();
  const hasToken = Boolean(env.GOOGLE_SHEETS_ACCESS_TOKEN?.trim());
  const hasServiceAccount = Boolean(
    env.GOOGLE_SERVICE_ACCOUNT_EMAIL?.trim() &&
      env.GOOGLE_SERVICE_ACCOUNT_PRIVATE_KEY?.trim()
  );

  if (!sheetId || (!hasToken && !hasServiceAccount)) {
    return null;
  }

  return new GoogleSheetsClient({
    sheetId,
    tabCards: env.SHEET_TAB_CARDS || "Cards",
    tabRules: env.SHEET_TAB_RULES || "Category_Rules",
    tabOverrides: env.SHEET_TAB_OVERRIDES || "Merchant_Overrides",
    tabAudit: env.SHEET_TAB_AUDIT || "Audit_Findings",
    tabProposedUpdates: env.SHEET_TAB_PROPOSED_UPDATES || "Proposed_Updates",
    tabFeedback: env.SHEET_TAB_FEEDBACK || "Form Responses 1",
    credentials: {
      serviceAccountEmail: env.GOOGLE_SERVICE_ACCOUNT_EMAIL,
      serviceAccountPrivateKey: env.GOOGLE_SERVICE_ACCOUNT_PRIVATE_KEY,
      directAccessToken: env.GOOGLE_SHEETS_ACCESS_TOKEN,
    },
    requestId,
    fetchFn,
  });
}

function validateOverrideInput(
  raw: CreateOverridePayload | null | undefined
): { ok: true; value: MerchantOverrideInput } | { ok: false; error: string } {
  const merchantName = typeof raw?.merchantName === "string" ? raw.merchantName.trim() : "";
  const bestCard = typeof raw?.bestCard === "string" ? raw.bestCard.trim() : "";
  if (!merchantName || !bestCard) {
    return { ok: false, error: "merchantName and bestCard are required." };
  }
  return {
    ok: true,
    value: {
      merchantName,
      keywords: typeof raw?.keywords === "string" ? raw.keywords.trim() : merchantName.toLowerCase(),
      bestCard,
      effectiveRate: typeof raw?.effectiveRate === "string" ? raw.effectiveRate.trim() : "",
      backupCard: typeof raw?.backupCard === "string" ? raw.backupCard.trim() : "",
      note: typeof raw?.note === "string" ? raw.note.trim() : "",
      linkedCategory: typeof raw?.linkedCategory === "string" ? raw.linkedCategory.trim() : "",
    },
  };
}

export async function handleApiRequest(
  request: Request,
  env: WorkerEnv,
  options: { fetchFn?: typeof fetch } = {}
): Promise<Response> {
  const start = Date.now();
  const url = new URL(request.url);
  const { pathname } = url;
  const requestId = request.headers.get("cf-ray") || crypto.randomUUID();

  if (!pathname.startsWith("/api/")) {
    return withStandardHeaders(new Response("Not Found", { status: 404 }), requestId);
  }

  const sheetsClient = createSheetsClient(env, requestId, options.fetchFn);
  const mode: "sheets" | "seed" = sheetsClient ? "sheets" : "seed";
  const authConfig: GoogleAuthConfig = {
    clientId: env.GOOGLE_OAUTH_CLIENT_ID,
    clientSecret: env.GOOGLE_OAUTH_CLIENT_SECRET,
    sessionSecret: env.AUTH_SESSION_SECRET,
    allowedEmails: env.ALLOWED_EMAILS,
  };
  const authState = getAuthConfigState(authConfig, url);

  let userEmail: string | undefined;
  let refreshedCookie: string | undefined;

  const finalize = (res: Response): Response => {
    const out = withStandardHeaders(res, requestId, refreshedCookie);
    const logPayload = {
      event: "api_request",
      requestId,
      method: request.method,
      path: pathname,
      status: out.status,
      durationMs: Date.now() - start,
      mode,
      user: userEmail,
    };
    if (out.status >= 500) {
      console.error(JSON.stringify(logPayload));
    } else {
      console.log(JSON.stringify(logPayload));
    }
    return out;
  };

  try {
    // CSRF check on all mutating API requests
    if (
      (request.method === "POST" ||
        request.method === "PUT" ||
        request.method === "DELETE") &&
      !isSameOriginRequest(request, url)
    ) {
      return finalize(jsonResponse({ error: "Cross-origin write rejected." }, 403));
    }

    // Public health check
    if (pathname === "/api/health" && request.method === "GET") {
      return finalize(
        jsonResponse({
          ok: true,
          mode,
          authEnabled: !authState.devBypass,
          timestamp: new Date().toISOString(),
        })
      );
    }

    // Public auth routes
    if (pathname === "/api/auth/session" && request.method === "GET") {
      const session = await getSessionFromRequest(request, url, authConfig);
      refreshedCookie = session.refreshedCookie;
      userEmail = session.user?.email;
      return finalize(
        jsonResponse({
          authenticated: session.authenticated,
          authEnabled: session.authEnabled,
          configured: session.configured,
          user: session.user,
        })
      );
    }

    if (pathname === "/api/auth/login" && request.method === "GET") {
      return finalize(await createLoginRedirect(url, authConfig));
    }

    if (pathname === "/api/auth/callback" && request.method === "GET") {
      return finalize(
        await handleOAuthCallback(request, url, authConfig, {
          requestId,
          fetchFn: options.fetchFn,
        })
      );
    }

    if (pathname === "/api/auth/logout" && request.method === "POST") {
      return finalize(createLogoutResponse(url));
    }

    // Fail-closed auth guard for all other /api/* endpoints
    const session = await getSessionFromRequest(request, url, authConfig);
    refreshedCookie = session.refreshedCookie;
    userEmail = session.user?.email;

    if (!authState.devBypass && !authState.configured) {
      return finalize(
        jsonResponse(
          {
            error: "Authentication is not configured for this environment.",
            code: "AUTH_NOT_CONFIGURED",
          },
          503
        )
      );
    }
    if (!session.authenticated) {
      return finalize(
        jsonResponse(
          { error: "Authentication required", code: "UNAUTHORIZED" },
          401
        )
      );
    }

    // GET /api/data
    if (pathname === "/api/data" && request.method === "GET") {
      if (!sheetsClient) {
        if (authState.devBypass) {
          return finalize(
            jsonResponse({
              mode: "seed",
              cards: [],
              categoryRules: [],
              merchantOverrides: [],
              auditFindings: [],
              proposedUpdates: [],
            })
          );
        }
        return finalize(
          jsonResponse(
            {
              error: "Google Sheets credentials are not configured.",
              code: "SHEETS_NOT_CONFIGURED",
            },
            503
          )
        );
      }

      const snapshot = await sheetsClient.readSnapshot();
      return finalize(jsonResponse(snapshot));
    }

    // POST /api/overrides
    if (pathname === "/api/overrides" && request.method === "POST") {
      let body: CreateOverridePayload;
      try {
        body = (await request.json()) as CreateOverridePayload;
      } catch {
        return finalize(jsonResponse({ error: "Invalid JSON body." }, 400));
      }

      const validated = validateOverrideInput(body);
      if (!validated.ok) {
        return finalize(jsonResponse({ error: validated.error }, 400));
      }

      if (!sheetsClient) {
        if (authState.devBypass) {
          return finalize(
            jsonResponse({
              ok: true,
              persisted: false,
              mode: "seed",
              action: "appended",
              override: validated.value,
            })
          );
        }
        return finalize(
          jsonResponse(
            { error: "Google Sheets credentials are not configured.", code: "SHEETS_NOT_CONFIGURED" },
            503
          )
        );
      }

      const result = await sheetsClient.upsertMerchantOverride(validated.value);
      return finalize(
        jsonResponse({
          ok: true,
          persisted: true,
          mode: "sheets",
          action: result.action,
          rowNumber: result.rowNumber,
          override: validated.value,
        })
      );
    }

    // POST /api/fix-me
    if (pathname === "/api/fix-me" && request.method === "POST") {
      let body: CreateFixMePayload;
      try {
        body = (await request.json()) as CreateFixMePayload;
      } catch {
        return finalize(jsonResponse({ error: "Invalid JSON body." }, 400));
      }

      const requestLine =
        typeof body?.requestLine === "string" ? body.requestLine.trim() : "";
      if (!requestLine) {
        return finalize(jsonResponse({ error: "requestLine is required." }, 400));
      }

      const detailsJson =
        typeof body.details === "string"
          ? body.details
          : JSON.stringify(body.details ?? {});

      let overrideResult: { action: "updated" | "appended"; rowNumber: number } | null = null;
      const suggestedCheck = body.suggestedOverride
        ? validateOverrideInput(body.suggestedOverride)
        : null;

      if (!sheetsClient) {
        if (authState.devBypass) {
          return finalize(
            jsonResponse({
              ok: true,
              persisted: false,
              mode: "seed",
              overrideApplied: Boolean(suggestedCheck?.ok),
            })
          );
        }
        return finalize(
          jsonResponse(
            { error: "Google Sheets credentials are not configured.", code: "SHEETS_NOT_CONFIGURED" },
            503
          )
        );
      }

      let statusLabel = "";
      if (suggestedCheck?.ok) {
        overrideResult = await sheetsClient.upsertMerchantOverride(suggestedCheck.value);
        statusLabel = `Processed (${new Date().toISOString().slice(0, 10)})`;
      } else {
        statusLabel = `Needs Code Review (${new Date().toISOString().slice(0, 10)})`;
      }

      await sheetsClient.appendFixMeFeedback(requestLine, detailsJson, statusLabel);
      return finalize(
        jsonResponse({
          ok: true,
          persisted: true,
          mode: "sheets",
          statusLabel,
          overrideApplied: Boolean(overrideResult),
          overrideAction: overrideResult?.action ?? null,
        })
      );
    }

    // POST /api/classify-merchant
    if (pathname === "/api/classify-merchant" && request.method === "POST") {
      let body: ClassifyMerchantPayload;
      try {
        body = (await request.json()) as ClassifyMerchantPayload;
      } catch {
        return finalize(jsonResponse({ error: "Invalid JSON body." }, 400));
      }

      const query = typeof body?.query === "string" ? body.query.trim() : "";
      if (!query || query.length > 120) {
        return finalize(
          jsonResponse({ error: "query (1-120 chars) is required." }, 400)
        );
      }

      const geminiKey = env.GEMINI_API_KEY?.trim() || "";
      if (!geminiKey) {
        return finalize(
          jsonResponse(
            {
              error: "AI merchant classification is not configured.",
              code: "AI_NOT_CONFIGURED",
            },
            503
          )
        );
      }

      let categories = Array.isArray(body.categories)
        ? body.categories
            .map((c) => (typeof c === "string" ? c.trim() : ""))
            .filter(Boolean)
        : [];
      if (!categories.length && sheetsClient) {
        const snapshot = await sheetsClient.readSnapshot();
        categories = snapshot.categoryRules
          .map((r) => r["Category"] || "")
          .filter(Boolean);
      }

      const classifyStart = Date.now();
      const result = await classifyMerchantWithGemini(query, categories, geminiKey, {
        requestId,
        fetchFn: options.fetchFn,
      });
      console.log(
        JSON.stringify({
          event: "merchant_classify",
          requestId,
          query,
          category: result.category,
          confidence: result.confidence,
          usedSearch: result.usedSearch,
          model: result.model,
          durationMs: Date.now() - classifyStart,
        })
      );
      return finalize(jsonResponse({ ok: true, ...result }));
    }

    // POST /api/audit/dismiss
    if (pathname === "/api/audit/dismiss" && request.method === "POST") {
      let body: DismissAuditPayload;
      try {
        body = (await request.json()) as DismissAuditPayload;
      } catch {
        return finalize(jsonResponse({ error: "Invalid JSON body." }, 400));
      }

      const date = typeof body?.date === "string" ? body.date.trim() : "";
      const amount = typeof body?.amount === "string" ? body.amount.trim() : "";
      const merchant = typeof body?.merchant === "string" ? body.merchant.trim() : "";
      const cardUsed = typeof body?.cardUsed === "string" ? body.cardUsed.trim() : "";
      if (!date || !amount || !merchant || !cardUsed) {
        return finalize(
          jsonResponse(
            { error: "date, amount, merchant, and cardUsed are required." },
            400
          )
        );
      }

      if (!sheetsClient) {
        if (authState.devBypass) {
          return finalize(
            jsonResponse({ ok: true, persisted: false, mode: "seed" })
          );
        }
        return finalize(
          jsonResponse(
            { error: "Google Sheets credentials are not configured.", code: "SHEETS_NOT_CONFIGURED" },
            503
          )
        );
      }

      const result = await sheetsClient.dismissAuditFinding({
        date,
        amount,
        merchant,
        cardUsed,
      });
      if (!result.ok) {
        return finalize(
          jsonResponse({ ok: false, code: result.code, error: result.error }, result.httpStatus)
        );
      }
      return finalize(jsonResponse({ ...result, persisted: true }));
    }

    // POST /api/updates/:id/decision
    const decisionMatch = pathname.match(/^\/api\/updates\/([^/]+)\/decision$/);
    if (decisionMatch && request.method === "POST") {
      const updateId = decodeURIComponent(decisionMatch[1]).trim();
      if (!updateId) {
        return finalize(jsonResponse({ error: "Missing update ID." }, 400));
      }

      let body: DecisionPayload;
      try {
        body = (await request.json()) as DecisionPayload;
      } catch {
        return finalize(jsonResponse({ error: "Invalid JSON body." }, 400));
      }

      const decision = String(body?.decision ?? "").trim().toLowerCase();
      if (decision !== "accept" && decision !== "reject") {
        return finalize(
          jsonResponse({ error: 'decision must be "accept" or "reject".' }, 400)
        );
      }

      if (!sheetsClient) {
        if (authState.devBypass) {
          return finalize(
            jsonResponse({
              ok: true,
              persisted: false,
              mode: "seed",
              updateId,
              status: decision === "accept" ? "Applied" : "Rejected",
            })
          );
        }
        return finalize(
          jsonResponse(
            { error: "Google Sheets credentials are not configured.", code: "SHEETS_NOT_CONFIGURED" },
            503
          )
        );
      }

      const decidedBy = session.user?.email || "unknown";
      const result = await sheetsClient.decideProposedUpdate(
        updateId,
        decision,
        decidedBy,
        { force: Boolean(body.force) }
      );
      if (!result.ok) {
        return finalize(
          jsonResponse(
            {
              ok: false,
              code: result.code,
              error: result.error,
              status: result.status,
              expected: result.expected,
              actual: result.actual,
              targetTab: result.targetTab,
              targetKey: result.targetKey,
              field: result.field,
            },
            result.httpStatus
          )
        );
      }

      return finalize(jsonResponse(result, result.httpStatus));
    }

    return finalize(jsonResponse({ error: `Route not found: ${pathname}` }, 404));
  } catch (err) {
    if (err instanceof UpstreamHttpError && err.status === 429) {
      const retryAfterSeconds = err.retryAfterSeconds ?? 60;
      console.error(
        JSON.stringify({
          event: "rate_limited",
          requestId,
          service: err.service,
          retryAfterSeconds,
          method: request.method,
          path: pathname,
        })
      );
      const res = jsonResponse(
        {
          error: `Rate limit reached for ${err.service}. Please wait ~${retryAfterSeconds} seconds and try again.`,
          code: "RATE_LIMITED",
          service: err.service,
          retryAfterSeconds,
          requestId,
        },
        429
      );
      res.headers.set("Retry-After", String(retryAfterSeconds));
      return finalize(res);
    }

    const message = err instanceof Error ? err.message : String(err);
    console.error(
      JSON.stringify({
        event: "api_error",
        requestId,
        method: request.method,
        path: pathname,
        error: message,
      })
    );
    return finalize(jsonResponse({ error: message, requestId }, 500));
  }
}

export default {
  async fetch(request: Request, env: WorkerEnv): Promise<Response> {
    return handleApiRequest(request, env);
  },
} satisfies ExportedHandler<WorkerEnv>;
