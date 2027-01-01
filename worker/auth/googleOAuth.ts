import { fetchWithRetry } from "../lib/http.ts";
import {
  generatePkcePair,
  isEmailAllowed,
  isLocalhostUrl,
  parseCookies,
  randomHex,
  serializeCookie,
  signCookiePayload,
  verifyCookiePayload,
  type SessionPayload,
  type SessionUser,
} from "./session.ts";

export const OAUTH_STATE_COOKIE = "bc_oauth_state";
export const SESSION_COOKIE = "bc_session";
export const SESSION_TTL_SECONDS = 30 * 24 * 60 * 60; // 30 days
export const SESSION_RENEW_AFTER_SECONDS = 15 * 24 * 60 * 60; // slide after 15 days
const STATE_TTL_SECONDS = 600; // 10 minutes
const OAUTH_FETCH_TIMEOUT_MS = 10_000;

const GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth";
const GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token";
const GOOGLE_USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo";

export interface GoogleAuthConfig {
  clientId?: string;
  clientSecret?: string;
  sessionSecret?: string;
  allowedEmails?: string;
}

export interface AuthConfigState {
  configured: boolean;
  devBypass: boolean;
  missing: string[];
}

export interface SessionResult {
  authenticated: boolean;
  authEnabled: boolean;
  configured: boolean;
  user?: SessionUser;
  refreshedCookie?: string;
}

interface OAuthStatePayload {
  state: string;
  codeVerifier: string;
  exp: number;
}

interface GoogleTokenResponse {
  access_token?: string;
  error?: string;
}

interface GoogleUserInfo {
  email?: string;
  email_verified?: boolean;
  name?: string;
  picture?: string;
}

export function getAuthConfigState(
  config: GoogleAuthConfig,
  url: URL
): AuthConfigState {
  const missing: string[] = [];
  if (!config.clientId?.trim()) missing.push("GOOGLE_OAUTH_CLIENT_ID");
  if (!config.clientSecret?.trim()) missing.push("GOOGLE_OAUTH_CLIENT_SECRET");
  if (!config.sessionSecret?.trim()) missing.push("AUTH_SESSION_SECRET");
  if (!config.allowedEmails?.trim()) missing.push("ALLOWED_EMAILS");

  const configured = missing.length === 0;
  // Dev bypass is ONLY permitted on localhost when OAuth client ID is unset.
  // Any non-localhost deployment (e.g. *.workers.dev) ALWAYS fails closed.
  const devBypass = isLocalhostUrl(url) && !config.clientId?.trim();

  return { configured, devBypass, missing };
}

function redirectWithCookies(location: string, cookies: string[] = []): Response {
  const headers = new Headers({
    Location: location,
    "Cache-Control": "no-store",
  });
  for (const cookie of cookies) {
    headers.append("Set-Cookie", cookie);
  }
  return new Response(null, { status: 302, headers });
}

export function createLogoutResponse(url: URL): Response {
  const secure = url.protocol === "https:";
  const clearSession = serializeCookie(SESSION_COOKIE, "", {
    maxAge: 0,
    httpOnly: true,
    secure,
    sameSite: "Lax",
    path: "/",
  });
  return new Response(JSON.stringify({ ok: true }), {
    status: 200,
    headers: {
      "Content-Type": "application/json",
      "Cache-Control": "no-store",
      "Set-Cookie": clearSession,
    },
  });
}

export async function createLoginRedirect(
  url: URL,
  config: GoogleAuthConfig
): Promise<Response> {
  const stateInfo = getAuthConfigState(config, url);
  if (!stateInfo.configured) {
    return redirectWithCookies("/?auth_error=not_configured");
  }

  const state = randomHex(16);
  const { codeVerifier, codeChallenge } = await generatePkcePair();
  const exp = Math.floor(Date.now() / 1000) + STATE_TTL_SECONDS;
  const signedState = await signCookiePayload(
    { state, codeVerifier, exp } satisfies OAuthStatePayload,
    config.sessionSecret!.trim()
  );

  const authUrl = new URL(GOOGLE_AUTH_URL);
  authUrl.searchParams.set("client_id", config.clientId!.trim());
  authUrl.searchParams.set("redirect_uri", `${url.origin}/api/auth/callback`);
  authUrl.searchParams.set("response_type", "code");
  authUrl.searchParams.set("scope", "openid email profile");
  authUrl.searchParams.set("state", state);
  authUrl.searchParams.set("code_challenge", codeChallenge);
  authUrl.searchParams.set("code_challenge_method", "S256");
  authUrl.searchParams.set("prompt", "select_account");

  const stateCookie = serializeCookie(OAUTH_STATE_COOKIE, signedState, {
    maxAge: STATE_TTL_SECONDS,
    httpOnly: true,
    secure: url.protocol === "https:",
    sameSite: "Lax",
    path: "/",
  });

  return redirectWithCookies(authUrl.toString(), [stateCookie]);
}

export async function handleOAuthCallback(
  request: Request,
  url: URL,
  config: GoogleAuthConfig,
  options: { requestId?: string; fetchFn?: typeof fetch } = {}
): Promise<Response> {
  const secure = url.protocol === "https:";
  const clearStateCookie = serializeCookie(OAUTH_STATE_COOKIE, "", {
    maxAge: 0,
    httpOnly: true,
    secure,
    sameSite: "Lax",
    path: "/",
  });

  const stateInfo = getAuthConfigState(config, url);
  if (!stateInfo.configured) {
    return redirectWithCookies("/?auth_error=not_configured", [clearStateCookie]);
  }

  const oauthError = url.searchParams.get("error");
  if (oauthError) {
    console.error(
      JSON.stringify({
        event: "oauth_callback_error",
        requestId: options.requestId,
        reason: oauthError,
      })
    );
    return redirectWithCookies("/?auth_error=oauth_failed", [clearStateCookie]);
  }

  const code = url.searchParams.get("code");
  const returnedState = url.searchParams.get("state");
  const cookies = parseCookies(request.headers.get("Cookie"));
  const statePayload = await verifyCookiePayload<OAuthStatePayload>(
    cookies[OAUTH_STATE_COOKIE],
    config.sessionSecret!.trim()
  );

  if (
    !code ||
    !returnedState ||
    !statePayload ||
    statePayload.state !== returnedState
  ) {
    console.error(
      JSON.stringify({
        event: "oauth_callback_error",
        requestId: options.requestId,
        reason: "invalid_state_or_code",
      })
    );
    return redirectWithCookies("/?auth_error=oauth_failed", [clearStateCookie]);
  }

  let tokenRes: Response;
  try {
    tokenRes = await fetchWithRetry(
      GOOGLE_TOKEN_URL,
      {
        method: "POST",
        headers: { "Content-Type": "application/x-www-form-urlencoded" },
        body: new URLSearchParams({
          code,
          client_id: config.clientId!.trim(),
          client_secret: config.clientSecret!.trim(),
          redirect_uri: `${url.origin}/api/auth/callback`,
          grant_type: "authorization_code",
          code_verifier: statePayload.codeVerifier,
        }),
      },
      {
        service: "google_oauth",
        op: "POST token",
        requestId: options.requestId,
        timeoutMs: OAUTH_FETCH_TIMEOUT_MS,
        retries: 0,
        retryOnStatus: false,
        fetchFn: options.fetchFn,
      }
    );
  } catch {
    return redirectWithCookies("/?auth_error=oauth_failed", [clearStateCookie]);
  }

  if (!tokenRes.ok) {
    return redirectWithCookies("/?auth_error=oauth_failed", [clearStateCookie]);
  }

  const tokenData = (await tokenRes.json()) as GoogleTokenResponse;
  if (!tokenData.access_token) {
    return redirectWithCookies("/?auth_error=oauth_failed", [clearStateCookie]);
  }

  let userInfoRes: Response;
  try {
    userInfoRes = await fetchWithRetry(
      GOOGLE_USERINFO_URL,
      {
        headers: { Authorization: `Bearer ${tokenData.access_token}` },
      },
      {
        service: "google_oauth",
        op: "GET userinfo",
        requestId: options.requestId,
        timeoutMs: OAUTH_FETCH_TIMEOUT_MS,
        retries: 1,
        fetchFn: options.fetchFn,
      }
    );
  } catch {
    return redirectWithCookies("/?auth_error=oauth_failed", [clearStateCookie]);
  }

  if (!userInfoRes.ok) {
    return redirectWithCookies("/?auth_error=oauth_failed", [clearStateCookie]);
  }

  const userInfo = (await userInfoRes.json()) as GoogleUserInfo;
  if (!userInfo.email || userInfo.email_verified !== true) {
    console.error(
      JSON.stringify({
        event: "oauth_callback_error",
        requestId: options.requestId,
        reason: "email_unverified",
      })
    );
    return redirectWithCookies("/?auth_error=oauth_failed", [clearStateCookie]);
  }

  if (!isEmailAllowed(userInfo.email, config.allowedEmails)) {
    console.error(
      JSON.stringify({
        event: "oauth_callback_denied",
        requestId: options.requestId,
        email: userInfo.email.trim().toLowerCase(),
      })
    );
    return redirectWithCookies("/?auth_error=unauthorized", [clearStateCookie]);
  }

  const now = Math.floor(Date.now() / 1000);
  const user: SessionUser = {
    email: userInfo.email.trim().toLowerCase(),
    name: userInfo.name?.trim() || userInfo.email.split("@")[0],
    picture: userInfo.picture,
  };
  const sessionToken = await signCookiePayload(
    {
      user,
      iat: now,
      exp: now + SESSION_TTL_SECONDS,
    } satisfies SessionPayload,
    config.sessionSecret!.trim()
  );

  const sessionCookie = serializeCookie(SESSION_COOKIE, sessionToken, {
    maxAge: SESSION_TTL_SECONDS,
    httpOnly: true,
    secure,
    sameSite: "Lax",
    path: "/",
  });

  return redirectWithCookies("/", [clearStateCookie, sessionCookie]);
}

export async function getSessionFromRequest(
  request: Request,
  url: URL,
  config: GoogleAuthConfig,
  nowSec = Math.floor(Date.now() / 1000)
): Promise<SessionResult> {
  const stateInfo = getAuthConfigState(config, url);

  if (stateInfo.devBypass) {
    return {
      authenticated: true,
      authEnabled: false,
      configured: false,
      user: { email: "local@localhost", name: "Local Dev" },
    };
  }

  if (!stateInfo.configured) {
    return {
      authenticated: false,
      authEnabled: true,
      configured: false,
    };
  }

  const cookies = parseCookies(request.headers.get("Cookie"));
  const secret = config.sessionSecret!.trim();
  const payload = await verifyCookiePayload<SessionPayload>(
    cookies[SESSION_COOKIE],
    secret,
    nowSec
  );
  if (!payload?.user?.email) {
    return {
      authenticated: false,
      authEnabled: true,
      configured: true,
    };
  }

  // Re-check allowlist on every request so revoking an email takes effect immediately
  if (!isEmailAllowed(payload.user.email, config.allowedEmails)) {
    return {
      authenticated: false,
      authEnabled: true,
      configured: true,
    };
  }

  let refreshedCookie: string | undefined;
  if (typeof payload.iat === "number" && nowSec - payload.iat >= SESSION_RENEW_AFTER_SECONDS) {
    const newToken = await signCookiePayload(
      {
        user: payload.user,
        iat: nowSec,
        exp: nowSec + SESSION_TTL_SECONDS,
      } satisfies SessionPayload,
      secret
    );
    refreshedCookie = serializeCookie(SESSION_COOKIE, newToken, {
      maxAge: SESSION_TTL_SECONDS,
      httpOnly: true,
      secure: url.protocol === "https:",
      sameSite: "Lax",
      path: "/",
    });
  }

  return {
    authenticated: true,
    authEnabled: true,
    configured: true,
    user: payload.user,
    refreshedCookie,
  };
}
