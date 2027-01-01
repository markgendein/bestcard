import { fetchWithRetry } from "../lib/http.ts";

const SHEETS_SCOPE = "https://www.googleapis.com/auth/spreadsheets";
const GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token";
const TOKEN_REFRESH_MARGIN_SEC = 300; // refresh 5 min before expiry
const TOKEN_TIMEOUT_MS = 10_000;

export interface GoogleAuthCredentials {
  serviceAccountEmail?: string;
  serviceAccountPrivateKey?: string;
  directAccessToken?: string;
}

interface CachedToken {
  token: string;
  expiresAtSec: number;
}

const tokenCache = new Map<string, CachedToken>();

export function clearGoogleTokenCache(): void {
  tokenCache.clear();
}

function base64UrlEncode(input: string | Uint8Array): string {
  const bytes =
    typeof input === "string" ? new TextEncoder().encode(input) : input;
  let binary = "";
  for (let i = 0; i < bytes.byteLength; i++) {
    binary += String.fromCharCode(bytes[i]);
  }
  return btoa(binary).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

function pemToArrayBuffer(pem: string): ArrayBuffer {
  const normalized = pem
    .replace(/\\n/g, "\n")
    .replace(/-----BEGIN PRIVATE KEY-----/g, "")
    .replace(/-----END PRIVATE KEY-----/g, "")
    .replace(/\s+/g, "");
  const binary = atob(normalized);
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i++) {
    bytes[i] = binary.charCodeAt(i);
  }
  return bytes.buffer;
}

export async function getGoogleAccessToken(
  credentials: GoogleAuthCredentials,
  options: { requestId?: string; fetchFn?: typeof fetch; nowSec?: number } = {}
): Promise<string> {
  if (credentials.directAccessToken?.trim()) {
    return credentials.directAccessToken.trim();
  }

  const email = credentials.serviceAccountEmail?.trim();
  const privateKeyPem = credentials.serviceAccountPrivateKey?.trim();
  if (!email || !privateKeyPem) {
    throw new Error("Google service account credentials are not configured.");
  }

  const now = options.nowSec ?? Math.floor(Date.now() / 1000);
  const cached = tokenCache.get(email);
  if (cached && cached.expiresAtSec - TOKEN_REFRESH_MARGIN_SEC > now) {
    return cached.token;
  }

  const header = base64UrlEncode(JSON.stringify({ alg: "RS256", typ: "JWT" }));
  const claim = base64UrlEncode(
    JSON.stringify({
      iss: email,
      scope: SHEETS_SCOPE,
      aud: GOOGLE_TOKEN_URL,
      iat: now,
      exp: now + 3600,
    })
  );
  const signingInput = `${header}.${claim}`;

  const cryptoKey = await crypto.subtle.importKey(
    "pkcs8",
    pemToArrayBuffer(privateKeyPem),
    { name: "RSASSA-PKCS1-v1_5", hash: "SHA-256" },
    false,
    ["sign"]
  );

  const signature = await crypto.subtle.sign(
    "RSASSA-PKCS1-v1_5",
    cryptoKey,
    new TextEncoder().encode(signingInput)
  );
  const jwt = `${signingInput}.${base64UrlEncode(new Uint8Array(signature))}`;

  const tokenRes = await fetchWithRetry(
    GOOGLE_TOKEN_URL,
    {
      method: "POST",
      headers: { "Content-Type": "application/x-www-form-urlencoded" },
      body: new URLSearchParams({
        grant_type: "urn:ietf:params:oauth:grant-type:jwt-bearer",
        assertion: jwt,
      }),
    },
    {
      service: "google_sa",
      op: "POST token",
      requestId: options.requestId,
      timeoutMs: TOKEN_TIMEOUT_MS,
      retries: 1,
      fetchFn: options.fetchFn,
    }
  );

  if (!tokenRes.ok) {
    const body = await tokenRes.text().catch(() => "");
    throw new Error(`Google OAuth token exchange failed (${tokenRes.status}): ${body}`);
  }

  const tokenJson = (await tokenRes.json()) as {
    access_token?: string;
    expires_in?: number;
  };
  if (!tokenJson.access_token) {
    throw new Error("Google OAuth token response missing access_token.");
  }

  const ttl = typeof tokenJson.expires_in === "number" ? tokenJson.expires_in : 3600;
  tokenCache.set(email, {
    token: tokenJson.access_token,
    expiresAtSec: now + ttl,
  });

  return tokenJson.access_token;
}
