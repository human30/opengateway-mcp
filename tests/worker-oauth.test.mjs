// The stateless OAuth flow: node --test tests/worker-oauth.test.mjs
import assert from "node:assert/strict";
import { test } from "node:test";
import worker from "../worker/src/index.js";

globalThis.caches = { default: { match: async () => null, put: async () => {} } };
const sent = []; // The keys that OpenGateway gets to see.
globalThis.fetch = async (url, init) => {
  assert.ok(String(url).startsWith("https://apis.opengateway.ai/"), `Unexpected request: ${url}`);
  sent.push(init.headers.Authorization);
  return Response.json({ error: { code: "invalid_api_key", message: "bad key" } }, { status: 401 });
};
const env = { OAUTH_SEALING_KEY: Buffer.from(crypto.getRandomValues(new Uint8Array(32))).toString("base64url") };
const base = "https://og-mcp.vamp.workers.dev", callback = "https://example.com/callback";
const apiKey = "sk-test-fake-key-123456";
const verifier = "test-verifier-0123456789-abcdefghijklmnopqrstuvwxyz";
const challenge = Buffer.from(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(verifier))).toString("base64url");

const call = (path, init = {}) => worker.fetch(new Request(base + path, init), env);
const post = (path, fields, headers = {}) => call(path, {
  method: "POST", headers: { "content-type": "application/x-www-form-urlencoded", ...headers },
  body: new URLSearchParams(fields),
});
const mcp = (headers) => call("/mcp", {
  method: "POST", headers: { "content-type": "application/json", ...headers },
  body: JSON.stringify({ jsonrpc: "2.0", id: 1, method: "tools/call", params: { name: "opengateway_credits", arguments: {} } }),
});
const bearer = (token) => ({ Authorization: `Bearer ${token}` });
const csrfOf = (page) => page.match(/name="csrf" value="([^"]+)"/)?.[1];

const registration = await call("/register", {
  method: "POST", headers: { "content-type": "application/json" },
  body: JSON.stringify({ redirect_uris: [callback], client_name: "Test <script>" }),
});
const { client_id } = await registration.json();
const request = {
  response_type: "code", client_id, redirect_uri: callback, state: "xyz", scope: "mcp",
  code_challenge: challenge, code_challenge_method: "S256", resource: base + "/mcp",
};
const authorizePath = (changes = {}) => `/authorize?${new URLSearchParams({ ...request, ...changes })}`;
// The page is opened, the key pasted and the form sent.
async function authorize(headers = {}) {
  const page = await (await call(authorizePath(), { headers })).text();
  return post("/authorize", { ...request, csrf: csrfOf(page), api_key: apiKey }, headers);
}
const exchange = async (changes = {}) => {
  const code = new URL((await authorize({ Origin: base })).headers.get("location")).searchParams.get("code");
  return post("/token", { grant_type: "authorization_code", code, redirect_uri: callback, client_id,
    code_verifier: verifier, resource: base + "/mcp", ...changes });
};

test("discovery", async () => {
  let reply = await call("/.well-known/oauth-protected-resource/mcp");
  assert.equal(reply.status, 200);
  const resource = await reply.json();
  assert.deepEqual([resource.resource, resource.authorization_servers], [base + "/mcp", [base]]);
  reply = await call("/.well-known/oauth-authorization-server");
  assert.equal(reply.status, 200);
  const server = await reply.json();
  assert.deepEqual([server.issuer, server.code_challenge_methods_supported], [base, ["S256"]]);
});

test("registration", () => {
  assert.equal(registration.status, 201);
  assert.ok(client_id);
});

test("the authorize page escapes the client's name", async () => {
  const reply = await call(authorizePath());
  const page = await reply.text();
  assert.equal(reply.status, 200);
  assert.ok(page.includes("저장되지 않아요"));
  assert.ok(!page.includes("<script>"));
  assert.ok(csrfOf(page));
});

test("the code comes back to the client", async () => {
  const reply = await authorize({ Origin: base });
  assert.equal(reply.status, 302);
  const back = new URL(reply.headers.get("location"));
  assert.equal(back.origin + back.pathname, callback);
  assert.equal(back.searchParams.get("state"), "xyz");
  assert.ok(!back.href.includes(apiKey));
});

test("a wrong PKCE verifier gets no token", async () => {
  const reply = await exchange({ code_verifier: "wrong-verifier-0123456789-abcdefghijklmnop" });
  assert.equal(reply.status, 400);
  assert.equal((await reply.json()).error, "invalid_grant");
});

test("tokens stand for the key that was pasted", async () => {
  const reply = await exchange();
  assert.equal(reply.status, 200);
  const token = await reply.json();
  assert.deepEqual([token.token_type, token.expires_in], ["Bearer", 3600]);

  const used = await mcp(bearer(token.access_token));
  assert.equal(used.status, 200);
  assert.ok((await used.text()).includes("invalid_api_key"));
  assert.equal(sent.at(-1), `Bearer ${apiKey}`);

  const count = sent.length;
  assert.equal((await mcp(bearer(token.access_token.slice(0, -3) + "AAA"))).status, 401);
  assert.equal((await mcp(bearer(token.refresh_token))).status, 401);
  // /mcp has to refuse other websites although the authorize page works from them.
  const foreign = { Origin: "https://evil.example", ...bearer(token.access_token) };
  assert.equal((await mcp(foreign)).status, 403);
  assert.equal(sent.length, count);

  const fresh = await post("/token", { grant_type: "refresh_token", refresh_token: token.refresh_token, client_id });
  assert.equal(fresh.status, 200);
  assert.ok((await fresh.json()).access_token);
});

test("without a key and with a plain one", async () => {
  const keyless = await mcp({});
  assert.equal(keyless.status, 401);
  assert.match(keyless.headers.get("www-authenticate"), /resource_metadata="https:\/\/og-mcp.*scope="mcp"/);
  const plain = await mcp(bearer("sk-raw-header-key-123"));
  assert.equal(plain.status, 200);
  assert.equal(sent.at(-1), "Bearer sk-raw-header-key-123");
});

// Gemini's web page sends its own origin, or "null".
for (const Origin of ["https://gemini.google.com", "null", base])
  test(`the authorize page works from ${Origin}`, async () => {
    const reply = await authorize({ Origin, Referer: "https://gemini.google.com/" });
    assert.equal(reply.status, 302);
    assert.ok(new URL(reply.headers.get("location")).searchParams.get("code"));
  });

test("nobody is sent to an address that wasn't registered", async () => {
  const reply = await call(authorizePath({ redirect_uri: "https://evil.example/cb" }));
  assert.equal(reply.status, 400);
  assert.equal(reply.headers.get("location"), null);
});
