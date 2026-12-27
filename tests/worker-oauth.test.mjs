// Stateless OAuth flow test: node tests/worker-oauth.test.mjs
import worker from "../worker/src/index.js";
globalThis.caches = { default: { match: async () => null, put: async () => {} } };
const realFetch = globalThis.fetch;
globalThis.fetch = async (url, init) => {
  if (String(url).startsWith("https://apis.opengateway.ai"))
    return new Response(JSON.stringify({error:{code:"invalid_api_key",message:"bad key"}}), {status:401, headers:{"content-type":"application/json"}});
  return realFetch(url, init);
};
const env = { OAUTH_SEALING_KEY: Buffer.from(crypto.getRandomValues(new Uint8Array(32))).toString("base64url") };
const base = "https://og-mcp.vamp.workers.dev";
const call = (path, init={}) => worker.fetch(new Request(base+path, init), env);
let r = await call("/.well-known/oauth-protected-resource/mcp"); console.log("prm", r.status, await r.text());
r = await call("/.well-known/oauth-authorization-server"); console.log("asm", r.status, (await r.text()).slice(0,120));
r = await call("/register", {method:"POST", headers:{"content-type":"application/json"}, body: JSON.stringify({redirect_uris:["https://example.com/callback"], client_name:"Test <script>"})});
const reg = await r.json(); console.log("register", r.status, !!reg.client_id);
const verifier = "test-verifier-0123456789-abcdefghijklmnopqrstuvwxyz";
const challenge = Buffer.from(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(verifier))).toString("base64url");
const authUrl = `/authorize?response_type=code&client_id=${encodeURIComponent(reg.client_id)}&redirect_uri=${encodeURIComponent("https://example.com/callback")}&state=xyz&scope=mcp&code_challenge=${challenge}&code_challenge_method=S256&resource=${encodeURIComponent(base+"/mcp")}`;
r = await call(authUrl); const html = await r.text(); console.log("authorize GET", r.status, html.includes("저장되지 않아요"), html.includes("<script>") ? "XSS!" : "escaped");
const csrf = html.match(/name="csrf" value="([^"]+)"/)[1];
const form = new URLSearchParams({response_type:"code",client_id:reg.client_id,redirect_uri:"https://example.com/callback",state:"xyz",scope:"mcp",code_challenge:challenge,code_challenge_method:"S256",resource:base+"/mcp",csrf,api_key:"sk-test-fake-key-123456"});
r = await call("/authorize", {method:"POST", headers:{"content-type":"application/x-www-form-urlencoded", Origin: base}, body: form});
console.log("authorize POST", r.status, r.headers.get("location")?.slice(0,60));
const code = new URL(r.headers.get("location")).searchParams.get("code");
r = await call("/token", {method:"POST", headers:{"content-type":"application/x-www-form-urlencoded"}, body: new URLSearchParams({grant_type:"authorization_code",code,redirect_uri:"https://example.com/callback",client_id:reg.client_id,code_verifier:"wrong-verifier-0123456789-abcdefghijklmnop",resource:base+"/mcp"})});
console.log("token wrong pkce", r.status);
r = await call("/token", {method:"POST", headers:{"content-type":"application/x-www-form-urlencoded"}, body: new URLSearchParams({grant_type:"authorization_code",code,redirect_uri:"https://example.com/callback",client_id:reg.client_id,code_verifier:verifier,resource:base+"/mcp"})});
const tok = await r.json(); console.log("token", r.status, tok.token_type, tok.expires_in, !!tok.refresh_token);
const mcp = (headers) => call("/mcp", {method:"POST", headers:{"content-type":"application/json",...headers}, body: JSON.stringify({jsonrpc:"2.0",id:1,method:"tools/call",params:{name:"opengateway_credits",arguments:{}}})});
r = await mcp({Authorization:"Bearer "+tok.access_token}); console.log("tools/call oauth", r.status, (await r.text()).includes("invalid_api_key"));
r = await mcp({}); console.log("keyless", r.status, r.headers.get("www-authenticate"));
r = await mcp({Authorization:"Bearer sk-raw-header-key-123"}); console.log("header BYOK", r.status, (await r.text()).includes("invalid_api_key"));
r = await mcp({Authorization:"Bearer "+tok.access_token.slice(0,-3)+"AAA"}); console.log("tampered", r.status);
r = await call("/token", {method:"POST", headers:{"content-type":"application/x-www-form-urlencoded"}, body: new URLSearchParams({grant_type:"refresh_token",refresh_token:tok.refresh_token,client_id:reg.client_id})});
console.log("refresh", r.status, !!(await r.json()).access_token);
// Origin cases: authorize page + form POST must work from browser
// contexts (Gemini web embed sends Origin: null or its own origin);
// /mcp must still reject cross-origin browser calls.
for (const origin of ["https://gemini.google.com", "null", base]) {
  r = await call(authUrl, {headers: {Origin: origin, Referer: "https://gemini.google.com/"}});
  const page = await r.text();
  const csrf2 = page.match(/name="csrf" value="([^"]+)"/)?.[1];
  console.log("authorize GET Origin", origin, r.status, !!csrf2);
  const form2 = new URLSearchParams({...Object.fromEntries(form), csrf: csrf2});
  r = await call("/authorize", {method:"POST", headers:{"content-type":"application/x-www-form-urlencoded", Origin: origin}, body: form2});
  console.log("authorize POST Origin", origin, r.status, !!r.headers.get("location"));
}
r = await mcp({Origin: "https://evil.example", Authorization: "Bearer " + tok.access_token});
console.log("mcp cross-origin blocked", r.status);
// open redirect attempt
r = await call(`/authorize?response_type=code&client_id=${encodeURIComponent(reg.client_id)}&redirect_uri=${encodeURIComponent("https://evil.example/cb")}&code_challenge=${challenge}&code_challenge_method=S256`);
console.log("open redirect blocked", r.status);
