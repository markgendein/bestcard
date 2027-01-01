import { describe, it } from "node:test";
import assert from "node:assert/strict";
import {
  SESSION_COOKIE,
  SESSION_RENEW_AFTER_SECONDS,
  SESSION_TTL_SECONDS,
  getAuthConfigState,
  getSessionFromRequest,
  type GoogleAuthConfig,
} from "../../worker/auth/googleOAuth.ts";
import {
  generatePkcePair,
  isEmailAllowed,
  isSameOriginRequest,
  signCookiePayload,
  verifyCookiePayload,
} from "../../worker/auth/session.ts";

const TEST_SECRET = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef";
const BASE_CONFIG: GoogleAuthConfig = {
  clientId: "test-client.apps.googleusercontent.com",
  clientSecret: "test-secret",
  sessionSecret: TEST_SECRET,
  allowedEmails: "mark@example.com, yael@example.com",
};

describe("PKCE & signed cookie helpers", () => {
  it("generates distinct PKCE verifier/challenge pairs", async () => {
    const a = await generatePkcePair();
    const b = await generatePkcePair();
    assert.ok(a.codeVerifier.length >= 43);
    assert.ok(a.codeChallenge.length >= 43);
    assert.notEqual(a.codeVerifier, a.codeChallenge);
    assert.notEqual(a.codeVerifier, b.codeVerifier);
  });

  it("signs, verifies, rejects tampering, and enforces expiration", async () => {
    const now = 1_800_000_000;
    const token = await signCookiePayload(
      { user: { email: "mark@example.com", name: "Mark" }, iat: now, exp: now + 60 },
      TEST_SECRET
    );
    const ok = await verifyCookiePayload<{ user: { email: string }; exp: number }>(
      token,
      TEST_SECRET,
      now + 10
    );
    assert.equal(ok?.user.email, "mark@example.com");

    assert.equal(await verifyCookiePayload(token, "wrong-secret", now + 10), null);
    assert.equal(await verifyCookiePayload(`${token}x`, TEST_SECRET, now + 10), null);
    assert.equal(await verifyCookiePayload(token, TEST_SECRET, now + 61), null);
  });

  it("enforces email allowlist case-insensitively", () => {
    assert.equal(isEmailAllowed("MARK@Example.com", BASE_CONFIG.allowedEmails), true);
    assert.equal(isEmailAllowed("stranger@example.com", BASE_CONFIG.allowedEmails), false);
    assert.equal(isEmailAllowed("mark@example.com", ""), false);
  });
});

describe("tightened CSRF check", () => {
  const url = new URL("https://bestcard.markgendein.workers.dev/api/overrides");

  it("allows matching Origin and rejects mismatched Origin", () => {
    const good = new Request(url, {
      method: "POST",
      headers: { Origin: "https://bestcard.markgendein.workers.dev" },
    });
    const bad = new Request(url, {
      method: "POST",
      headers: { Origin: "https://evil.example" },
    });
    assert.equal(isSameOriginRequest(good, url), true);
    assert.equal(isSameOriginRequest(bad, url), false);
  });

  it("requires X-Requested-With: fetch when Origin is absent", () => {
    const missingBoth = new Request(url, { method: "POST" });
    const withHeader = new Request(url, {
      method: "POST",
      headers: { "X-Requested-With": "fetch" },
    });
    assert.equal(isSameOriginRequest(missingBoth, url), false);
    assert.equal(isSameOriginRequest(withHeader, url), true);
  });
});

describe("fail-closed gating, sliding renewal & revocation", () => {
  it("allows devBypass only on localhost when OAuth client ID is unset", () => {
    const local = getAuthConfigState({}, new URL("http://localhost:8787/api/data"));
    assert.equal(local.devBypass, true);

    const prod = getAuthConfigState({}, new URL("https://bestcard.markgendein.workers.dev/api/data"));
    assert.equal(prod.devBypass, false);
    assert.equal(prod.configured, false);
  });

  it("renews cookie when session is older than 15 days and revokes removed emails", async () => {
    const now = 1_800_000_000;
    const oldIat = now - SESSION_RENEW_AFTER_SECONDS - 10;
    const token = await signCookiePayload(
      {
        user: { email: "mark@example.com", name: "Mark" },
        iat: oldIat,
        exp: oldIat + SESSION_TTL_SECONDS,
      },
      TEST_SECRET
    );
    const url = new URL("https://bestcard.markgendein.workers.dev/api/data");
    const req = new Request(url, {
      headers: { Cookie: `${SESSION_COOKIE}=${encodeURIComponent(token)}` },
    });

    const renewed = await getSessionFromRequest(req, url, BASE_CONFIG, now);
    assert.equal(renewed.authenticated, true);
    assert.match(renewed.refreshedCookie ?? "", new RegExp(`${SESSION_COOKIE}=`));
    assert.match(renewed.refreshedCookie ?? "", /HttpOnly/);
    assert.match(renewed.refreshedCookie ?? "", /Secure/);

    const freshToken = await signCookiePayload(
      {
        user: { email: "mark@example.com", name: "Mark" },
        iat: now - 60,
        exp: now + SESSION_TTL_SECONDS,
      },
      TEST_SECRET
    );
    const freshReq = new Request(url, {
      headers: { Cookie: `${SESSION_COOKIE}=${encodeURIComponent(freshToken)}` },
    });
    const fresh = await getSessionFromRequest(freshReq, url, BASE_CONFIG, now);
    assert.equal(fresh.authenticated, true);
    assert.equal(fresh.refreshedCookie, undefined);

    // Instant revocation when removed from ALLOWED_EMAILS
    const revoked = await getSessionFromRequest(
      freshReq,
      url,
      { ...BASE_CONFIG, allowedEmails: "yael@example.com" },
      now
    );
    assert.equal(revoked.authenticated, false);
  });
});
