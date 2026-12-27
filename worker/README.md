# Hosted Worker

Cloudflare Worker version of the OpenGateway MCP server: Streamable HTTP,
bring-your-own-key. It holds no OpenGateway key; every `tools/call` must carry
the caller's own key (`Authorization: Bearer <key>` or `X-OpenGateway-Key`),
and keyless tool calls are rejected. Media goes in as base64 data URLs and
results come back inline.

Tool definitions in `src/tools.js` are generated from the Python server's
schemas (`scripts/opengateway_mcp/schemas.py`, minus `save_to`/`preview`);
regenerate after changing schemas. Handlers in `src/index.js` mirror
`scripts/opengateway_mcp/tools.py` against the same upstream API.

OAuth-only clients connect to the same `/mcp` URL: discovery at
`/.well-known/oauth-protected-resource/mcp`, dynamic registration at
`/register`, PKCE S256 at `/authorize` + `/token`. The user's key is sealed
(AES-GCM) into the issued tokens and never stored.

Deploy with Wrangler (`wrangler deploy`) or the Workers API. Set one secret,
`OAUTH_SEALING_KEY` (base64-encoded 32 random bytes), used only to seal OAuth
tokens; no bindings are needed. Duplicate paid requests within an hour return the first
result (Cache API, per colo) instead of billing again.
