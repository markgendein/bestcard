const TRANSIENT_STATUS_CODES = new Set([408, 429, 500, 502, 503, 504]);
const DEFAULT_TIMEOUT_MS = 12_000;
const DEFAULT_BACKOFF_MS = [300, 900];

export class UpstreamHttpError extends Error {
  readonly status: number;
  readonly service: string;
  readonly retryAfterSeconds?: number;
  readonly bodySnippet: string;

  constructor(
    service: string,
    status: number,
    message: string,
    options: { retryAfterSeconds?: number; bodySnippet?: string } = {}
  ) {
    super(message);
    this.name = "UpstreamHttpError";
    this.service = service;
    this.status = status;
    this.retryAfterSeconds = options.retryAfterSeconds;
    this.bodySnippet = options.bodySnippet ?? "";
  }
}

export function parseRetryAfterSeconds(response: Response): number | undefined {
  const raw = response.headers.get("Retry-After");
  if (!raw) return undefined;
  const seconds = Number(raw.trim());
  if (Number.isFinite(seconds) && seconds >= 0) {
    return Math.ceil(seconds);
  }
  const dateMs = Date.parse(raw.trim());
  if (Number.isFinite(dateMs)) {
    return Math.max(0, Math.ceil((dateMs - Date.now()) / 1000));
  }
  return undefined;
}

export interface RetryOptions {
  service: string;
  op: string;
  requestId?: string;
  timeoutMs?: number;
  retries?: number;
  backoffMs?: number[];
  retryOnStatus?: boolean;
  fetchFn?: typeof fetch;
  sleepFn?: (ms: number) => Promise<void>;
}

function defaultSleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function isTimeoutError(err: unknown): boolean {
  if (!(err instanceof Error)) return false;
  return (
    err.name === "TimeoutError" ||
    err.name === "AbortError" ||
    /timed out/i.test(err.message)
  );
}

function parseRetryAfterMs(response: Response): number | null {
  const seconds = parseRetryAfterSeconds(response);
  if (seconds === undefined) return null;
  return Math.min(seconds * 1000, 5_000);
}

export async function fetchWithRetry(
  url: string,
  init: RequestInit,
  options: RetryOptions
): Promise<Response> {
  const fetchFn = options.fetchFn ?? fetch;
  const sleepFn = options.sleepFn ?? defaultSleep;
  const timeoutMs = options.timeoutMs ?? DEFAULT_TIMEOUT_MS;
  const maxRetries = options.retries ?? DEFAULT_BACKOFF_MS.length;
  const backoff = options.backoffMs ?? DEFAULT_BACKOFF_MS;
  const retryOnStatus = options.retryOnStatus ?? true;
  const totalAttempts = 1 + Math.max(0, maxRetries);

  for (let attempt = 1; attempt <= totalAttempts; attempt++) {
    const start = Date.now();
    try {
      const signal = init.signal ?? AbortSignal.timeout(timeoutMs);
      const response = await fetchFn(url, { ...init, signal });
      const durationMs = Date.now() - start;

      if (
        retryOnStatus &&
        TRANSIENT_STATUS_CODES.has(response.status) &&
        attempt < totalAttempts
      ) {
        const retryAfter = parseRetryAfterMs(response);
        const delayMs =
          retryAfter ?? backoff[Math.min(attempt - 1, backoff.length - 1)] ?? 300;
        console.log(
          JSON.stringify({
            event: "upstream_retry",
            requestId: options.requestId,
            service: options.service,
            op: options.op,
            status: response.status,
            durationMs,
            attempt,
            totalAttempts,
            retryInMs: delayMs,
          })
        );
        await sleepFn(delayMs);
        continue;
      }

      if (!response.ok) {
        console.error(
          JSON.stringify({
            event: "upstream_error",
            requestId: options.requestId,
            service: options.service,
            op: options.op,
            status: response.status,
            durationMs,
            attempt,
            totalAttempts,
          })
        );
      }

      return response;
    } catch (err) {
      const durationMs = Date.now() - start;
      const statusLabel = isTimeoutError(err) ? "timeout" : "network_error";
      if (attempt < totalAttempts) {
        const delayMs =
          backoff[Math.min(attempt - 1, backoff.length - 1)] ?? 300;
        console.log(
          JSON.stringify({
            event: "upstream_retry",
            requestId: options.requestId,
            service: options.service,
            op: options.op,
            status: statusLabel,
            durationMs,
            attempt,
            totalAttempts,
            retryInMs: delayMs,
          })
        );
        await sleepFn(delayMs);
        continue;
      }

      console.error(
        JSON.stringify({
          event: "upstream_error",
          requestId: options.requestId,
          service: options.service,
          op: options.op,
          status: statusLabel,
          durationMs,
          attempt,
          totalAttempts,
          error: err instanceof Error ? err.message : String(err),
        })
      );
      throw err;
    }
  }

  throw new Error(`Unreachable retry exit for ${options.service} ${options.op}`);
}

export function safeExternalUrl(raw: string | undefined | null): string | null {
  const value = (raw ?? "").trim();
  if (!value) return null;
  try {
    const parsed = new URL(value);
    if (parsed.protocol === "https:" || parsed.protocol === "http:") {
      return parsed.toString();
    }
    return null;
  } catch {
    return null;
  }
}
