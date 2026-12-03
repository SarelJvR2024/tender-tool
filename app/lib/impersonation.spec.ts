import { describe, expect, it } from "vitest";
import { createClient as createSupabaseJsClient } from "@supabase/supabase-js";

// QA Edge-Case pass: lib/supabase/server.ts's createClient() hydrates an
// impersonated request by calling `impersonated.auth.setSession({access_token,
// refresh_token})` with the SAME two tokens stored, once, in the
// tt_impersonation cookie by lib/impersonation.ts's startImpersonation() -
// that cookie is never rewritten again for the rest of its
// IMPERSONATION_MAX_AGE_SECONDS (4h) life, and createClient() uses
// `persistSession: false` on a brand-new ephemeral client every single
// request, so whatever setSession() returns is never written anywhere.
//
// @supabase/auth-js's own setSession() (GoTrueClient.ts, _setSession()):
// once the stored access_token's own JWT `exp` has passed, it calls
// `_callRefreshToken(refresh_token)` - a real network call to Supabase's
// own `/token?grant_type=refresh_token` endpoint, which ROTATES the refresh
// token (standard, non-configurable Supabase Auth behaviour: a refresh
// token is a one-time bearer credential - using it issues a new
// access/refresh pair and invalidates the one just used). The newly
// rotated refresh token is only ever present in setSession()'s own return
// value - createClient() never reads or persists it back into the cookie.
//
// So: the FIRST request made after the cookie's original access token's
// own ~1h TTL expires successfully refreshes (the original refresh token's
// first, only legitimate use) - but that succeeds into a client that's
// about to be thrown away at the end of this one request, with the newly
// rotated token going nowhere. Every request after that still has only the
// ORIGINAL (now-already-consumed) refresh_token in the cookie, and
// `_callRefreshToken()` on an already-used refresh token is a real,
// documented Supabase Auth failure (not a network blip - no retry fires
// for it, confirmed by reading `_refreshAccessToken()`'s own retry
// predicate, `isAuthRetryableFetchError`, which a plain 400 `invalid_grant`
// response does not satisfy). createClient() (`lib/supabase/server.ts`)
// never checks setSession()'s own returned `error` at all - it just
// returns the client regardless, so every downstream `supabase.auth.getUser()`
// call (which is to say nearly every page/Server Action in this app) sees
// `user: null` and redirects to /login - the admin's "View Tenant
// Workspace" session dies well before the 4-hour ceiling
// IMPERSONATION_MAX_AGE_SECONDS's own header comment describes as the
// bound on how long it can "silently linger".
//
// This test exercises the REAL, unmodified @supabase/supabase-js dependency
// this app's own createClient() relies on (not a reimplementation) against
// a minimal fake Auth server standing in for Supabase's own `/token`
// endpoint, modelling exactly the "same original refresh_token, used
// twice" shape createClient()'s own per-request, never-persisted pattern
// produces. next/headers' cookies() needs a live Next.js request scope, so
// (same "verify the testable mechanism directly, document the surrounding
// Server Component wiring by precise reading" precedent this codebase
// already uses for other request-scoped code, e.g. Findings 144/165/166/194)
// this is tested at the SDK level createClient() itself depends on, not by
// reimplementing cookies()/next/headers.

/** A fake JWT with a real exp claim - decodeJWT() only base64url-decodes, never verifies a signature, so a 3-part string with valid base64url segments is enough. */
function fakeJwt(exp: number): string {
  const b64url = (obj: unknown) => Buffer.from(JSON.stringify(obj)).toString("base64url");
  return `${b64url({ alg: "HS256" })}.${b64url({ sub: "target-user", exp })}.sig`;
}

const ORIGINAL_ACCESS_TOKEN = fakeJwt(Math.floor(Date.now() / 1000) - 3600); // expired 1h ago
const ORIGINAL_REFRESH_TOKEN = "refresh-original-mint";

function makeFakeAuthServer() {
  const usedRefreshTokens = new Set<string>();
  let refreshCalls = 0;
  const fetchImpl: typeof fetch = async (input, init) => {
    const url = typeof input === "string" ? input : input.toString();
    if (url.includes("/token?grant_type=refresh_token")) {
      refreshCalls++;
      const body = JSON.parse((init?.body as string) ?? "{}");
      if (usedRefreshTokens.has(body.refresh_token)) {
        // The real shape Supabase's own GoTrue server returns for a
        // refresh token that was already consumed - a 400, not a 5xx, so
        // auth-js's own retry logic (which only retries a retryable
        // network/5xx-shaped failure) never fires for it.
        return new Response(
          JSON.stringify({ error: "invalid_grant", error_code: "refresh_token_already_used", msg: "Invalid Refresh Token: Already Used" }),
          { status: 400, headers: { "content-type": "application/json" } },
        );
      }
      usedRefreshTokens.add(body.refresh_token);
      const rotatedAccessToken = fakeJwt(Math.floor(Date.now() / 1000) + 3600);
      return new Response(
        JSON.stringify({
          access_token: rotatedAccessToken,
          refresh_token: `refresh-rotated-${refreshCalls}`,
          expires_in: 3600,
          expires_at: Math.floor(Date.now() / 1000) + 3600,
          token_type: "bearer",
          user: { id: "target-user" },
        }),
        { status: 200, headers: { "content-type": "application/json" } },
      );
    }
    throw new Error(`Unhandled fake-auth-server request: ${url}`);
  };
  return { fetchImpl, get refreshCalls() { return refreshCalls; } };
}

describe("impersonation cookie's stale refresh token (setSession reused across requests)", () => {
  it("the SAME original refresh_token succeeds exactly once, then fails on every later request - the real cookie's own tokens never change for its whole 4h life", async () => {
    const server = makeFakeAuthServer();
    const clientOptions = {
      auth: { autoRefreshToken: false, persistSession: false },
      global: { fetch: server.fetchImpl },
    };

    // Request 1: a brand-new ephemeral client, exactly what createClient()
    // builds per-request, hydrated with the cookie's ORIGINAL tokens.
    const request1Client = createSupabaseJsClient("https://fake-project.supabase.co", "fake-anon-key", clientOptions);
    const result1 = await request1Client.auth.setSession({ access_token: ORIGINAL_ACCESS_TOKEN, refresh_token: ORIGINAL_REFRESH_TOKEN });
    expect(result1.error).toBeNull();
    expect(result1.data.session).not.toBeNull();

    // Request 2: createClient() is called again for the NEXT page/Server
    // Action in the same impersonated browsing session - a brand-new
    // ephemeral client again (persistSession: false, nothing was ever
    // written back to the cookie), hydrated with the exact SAME,
    // now-already-consumed original tokens straight from the
    // never-rewritten cookie.
    const request2Client = createSupabaseJsClient("https://fake-project.supabase.co", "fake-anon-key", clientOptions);
    const result2 = await request2Client.auth.setSession({ access_token: ORIGINAL_ACCESS_TOKEN, refresh_token: ORIGINAL_REFRESH_TOKEN });

    // The real, reachable failure: the second (and every later) request's
    // own setSession() call fails outright.
    expect(result2.error).not.toBeNull();
    expect(result2.data.session).toBeNull();
    expect(server.refreshCalls).toBe(2);
  });
});
