import { fetchWithRetry, parseRetryAfterSeconds, safeExternalUrl, UpstreamHttpError } from "./http.ts";

const DEFAULT_CLASSIFY_MODELS = ["gemini-3.1-flash-lite", "gemini-flash-lite-latest"];
const CLASSIFY_TIMEOUT_MS = 9_000;
const MAX_SOURCES = 3;

const REDIRECT_HOST_MARKERS = [
  "vertexaisearch.cloud.google.com",
  "google.com/url",
];

export interface MerchantSource {
  title: string;
  url: string;
}

export interface MerchantClassification {
  merchantName: string;
  category: string;
  mccGuess: string;
  confidence: number;
  confidenceLevel: "High" | "Medium" | "Low";
  rationale: string;
  usedSearch: boolean;
  sources: MerchantSource[];
  model: string;
}

interface GeminiResponse {
  candidates?: Array<{
    content?: {
      parts?: Array<{ text?: string }>;
    };
    groundingMetadata?: {
      webSearchQueries?: string[];
      groundingChunks?: Array<{
        web?: { uri?: string; title?: string };
      }>;
    };
  }>;
}

interface RawClassification {
  merchantName?: unknown;
  category?: unknown;
  mccGuess?: unknown;
  confidence?: unknown;
  rationale?: unknown;
  sources?: unknown;
}

function stripJsonFences(rawText: string): string {
  let text = (rawText || "").trim();
  if (text.startsWith("```")) {
    text = text.replace(/^```(?:json)?\s*/i, "").replace(/\s*```$/, "");
  }
  if (!text.startsWith("{")) {
    const match = text.match(/\{[\s\S]*\}/);
    if (match) text = match[0];
  }
  return text.trim();
}

function isRedirectUrl(url: string): boolean {
  const lower = url.toLowerCase();
  return REDIRECT_HOST_MARKERS.some((m) => lower.includes(m));
}

function confidenceLevelFor(score: number): "High" | "Medium" | "Low" {
  if (score >= 80) return "High";
  if (score >= 50) return "Medium";
  return "Low";
}

function matchCategory(raw: string, allowed: string[]): string {
  const target = raw.trim().toLowerCase();
  if (!target) {
    return allowed.find((c) => c.toLowerCase().includes("everywhere else")) || "Everywhere Else (Catch-All)";
  }
  const exact = allowed.find((c) => c.trim().toLowerCase() === target);
  if (exact) return exact;
  const partial = allowed.find(
    (c) => c.toLowerCase().includes(target) || target.includes(c.toLowerCase())
  );
  if (partial) return partial;
  return allowed.find((c) => c.toLowerCase().includes("everywhere else")) || "Everywhere Else (Catch-All)";
}

function collectSources(rawSources: unknown, groundingUrls: MerchantSource[]): MerchantSource[] {
  const out: MerchantSource[] = [];
  const seen = new Set<string>();

  const pushIfValid = (urlRaw: string, titleRaw: string, allowRedirect: boolean) => {
    const safe = safeExternalUrl(urlRaw);
    if (!safe) return;
    if (!allowRedirect && isRedirectUrl(safe)) return;
    if (seen.has(safe)) return;
    seen.add(safe);
    let title = titleRaw.trim();
    if (!title) {
      try {
        title = new URL(safe).hostname.replace(/^www\./, "");
      } catch {
        title = "Source";
      }
    }
    out.push({ title, url: safe });
  };

  if (Array.isArray(rawSources)) {
    for (const s of rawSources) {
      if (s && typeof s === "object") {
        const obj = s as { url?: unknown; title?: unknown };
        if (typeof obj.url === "string") {
          pushIfValid(obj.url, typeof obj.title === "string" ? obj.title : "", false);
        }
      } else if (typeof s === "string") {
        pushIfValid(s, "", false);
      }
      if (out.length >= MAX_SOURCES) return out;
    }
  }

  for (const g of groundingUrls) {
    pushIfValid(g.url, g.title, false);
    if (out.length >= MAX_SOURCES) return out;
  }

  // Only include redirect wrappers if no direct URLs were returned at all
  if (out.length === 0) {
    for (const g of groundingUrls) {
      pushIfValid(g.url, g.title, true);
      if (out.length >= MAX_SOURCES) return out;
    }
  }

  return out;
}

export async function classifyMerchantWithGemini(
  query: string,
  categories: string[],
  apiKey: string,
  options: {
    requestId?: string;
    fetchFn?: typeof fetch;
    models?: string[];
  } = {}
): Promise<MerchantClassification> {
  const trimmedKey = apiKey.trim();
  if (!trimmedKey) {
    throw new Error("GEMINI_API_KEY is not configured.");
  }

  const models = options.models ?? DEFAULT_CLASSIFY_MODELS;
  const fallbackCategories = categories.length
    ? categories
    : ["Groceries / Supermarkets", "Dining / Restaurants", "Everywhere Else (Catch-All)"];

  const prompt = [
    "Classify the following merchant for U.S. credit card rewards (MCC category).",
    "Use Google Search to verify what the business is if there is any doubt.",
    `Merchant query: ${JSON.stringify(query.trim())}`,
    `Available categories (pick the single best match): ${JSON.stringify(fallbackCategories)}`,
    "",
    "Return ONLY valid JSON (no markdown fences, no extra prose) with these exact keys:",
    '- "merchantName": canonical business name (string)',
    '- "category": exact string from Available categories (or "Everywhere Else (Catch-All)" if genuinely uncategorized or unsure)',
    '- "mccGuess": likely MCC code and short label, e.g. "MCC 5411 (Grocery Stores / Supermarkets)" or "Unknown"',
    '- "confidence": integer 0 to 100 reflecting how sure you are about the credit card reward coding',
    '- "rationale": 1-2 concise sentences explaining what the merchant is and why it maps to this category',
    '- "sources": array of up to 3 objects {"title": "...", "url": "https://..."} (prefer direct merchant/reference URLs, not search redirect wrappers)',
  ].join("\n");

  let lastError: unknown = null;
  for (const model of models) {
    const endpoint = `https://generativelanguage.googleapis.com/v1beta/models/${encodeURIComponent(
      model
    )}:generateContent?key=${encodeURIComponent(trimmedKey)}`;
    try {
      const res = await fetchWithRetry(
        endpoint,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            contents: [{ parts: [{ text: prompt }] }],
            tools: [{ google_search: {} }],
            generationConfig: { temperature: 0.1 },
          }),
        },
        {
          service: "gemini",
          op: `POST classify (${model})`,
          requestId: options.requestId,
          timeoutMs: CLASSIFY_TIMEOUT_MS,
          retries: 0,
          retryOnStatus: false,
          fetchFn: options.fetchFn,
        }
      );

      if (!res.ok) {
        const body = await res.text().catch(() => "");
        if (res.status === 429) {
          throw new UpstreamHttpError(
            "Gemini",
            429,
            `Gemini rate limit (429): ${body.slice(0, 200)}`,
            {
              retryAfterSeconds: parseRetryAfterSeconds(res) ?? 30,
              bodySnippet: body.slice(0, 200),
            }
          );
        }
        throw new Error(`Gemini HTTP ${res.status}: ${body.slice(0, 200)}`);
      }

      const body = (await res.json()) as GeminiResponse;
      const cand = body.candidates?.[0];
      const text = (cand?.content?.parts ?? []).map((p) => p.text ?? "").join("");
      const parsed = JSON.parse(stripJsonFences(text)) as RawClassification;

      const gm = cand?.groundingMetadata;
      const groundingChunks: MerchantSource[] = (gm?.groundingChunks ?? [])
        .map((c) => ({
          url: String(c.web?.uri ?? "").trim(),
          title: String(c.web?.title ?? "").trim(),
        }))
        .filter((s) => Boolean(s.url));

      const usedSearch = Boolean(
        (gm?.webSearchQueries && gm.webSearchQueries.length > 0) ||
          groundingChunks.length > 0
      );

      const rawConf = Number(parsed.confidence);
      const confidence = Number.isFinite(rawConf)
        ? Math.max(0, Math.min(100, Math.round(rawConf)))
        : 50;

      const merchantName =
        typeof parsed.merchantName === "string" && parsed.merchantName.trim()
          ? parsed.merchantName.trim()
          : query.trim();

      const category = matchCategory(
        typeof parsed.category === "string" ? parsed.category : "",
        fallbackCategories
      );

      const mccGuess =
        typeof parsed.mccGuess === "string" && parsed.mccGuess.trim()
          ? parsed.mccGuess.trim()
          : "Unknown";

      const rationale =
        typeof parsed.rationale === "string" && parsed.rationale.trim()
          ? parsed.rationale.trim()
          : `Classified "${merchantName}" as ${category}.`;

      return {
        merchantName,
        category,
        mccGuess,
        confidence,
        confidenceLevel: confidenceLevelFor(confidence),
        rationale,
        usedSearch,
        sources: collectSources(parsed.sources, groundingChunks),
        model,
      };
    } catch (err) {
      lastError = err;
    }
  }

  throw lastError instanceof Error
    ? lastError
    : new Error(String(lastError ?? "Merchant classification failed."));
}
