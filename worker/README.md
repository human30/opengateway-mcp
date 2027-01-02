# Hosted Worker

Cloudflare Worker version of the OpenGateway MCP server: Streamable HTTP,
bring-your-own-key. It holds no OpenGateway key; every `tools/call` must carry
the caller's own key (`Authorization: Bearer <key>` or `X-OpenGateway-Key`),
and keyless tool calls are rejected. Media goes in as base64 data URLs and
results come back inline.

Tool definitions in `src/tools.js` are generated from the Python server's
schemas (`scripts/opengateway_mcp/schemas.py`). `scripts/opengateway_mcp/hosted.py`
holds what the hosted servers publish differently: no `save_to`, `preview`, `files`
and `conversation`, and here a required `job_id` and a shorter wait for videos. After changing schemas, run `python3 worker/build_tools.py`; a test
fails while they differ. Handlers in `src/index.js` mirror
`scripts/opengateway_mcp/tools.py` against the same upstream API, `src/chat.js`
mirrors `chat.py`, `src/once.js` is the
counterpart of `once.py`, and `src/common.js` holds the models and prices of `api.py`.
`tests/test_chat.py` runs the same tests against both servers (the Worker's
part needs Node.js), and `tests/worker.test.mjs` covers what only the Worker does.

OAuth-only clients connect to the same `/mcp` URL: discovery at
`/.well-known/oauth-protected-resource/mcp`, dynamic registration at
`/register`, PKCE S256 at `/authorize` + `/token`. The user's key is sealed
(AES-GCM) into the issued tokens and never stored.

Deploy with Wrangler (`wrangler deploy`) or the Workers API. Set one secret,
`OAUTH_SEALING_KEY` (base64-encoded 32 random bytes), used only to seal OAuth
tokens; no bindings are needed.

## Duplicate payments

Two paid requests are the same when the key and the effective request are: the order of the
arguments doesn't matter, nor whether a default is spelled out. The second one joins the
first while it runs, and for an hour gets its result, instead of being billed again
(a video with `new_take` is always a new order). A
failure is shared only with those who were waiting; asking again after it is a new request.

This is best effort. Running requests are known only within one isolate (a `Map` in memory
holding plain state, never promises or I/O handles) and results only within one colo (Cache
API), so identical requests that arrive at the same moment in different isolates can both be
billed. Only shared state such as a Durable Object could rule that out. A joining request polls
that plain state within its own request context instead of awaiting another request's promise.
A request stays reserved for as long as it makes progress, which every step with OpenGateway
counts as; no step may take longer than 5 minutes. Those who joined get an error after 5 minutes
without an answer, which says that it may have been billed. If Cloudflare ends the first request
early, its reservation is dropped after 5.5 minutes of silence and the request can be made again.
