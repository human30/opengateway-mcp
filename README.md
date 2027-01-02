**English** | [한국어](README.ko.md)

# OpenGateway MCP

An MCP server that, with a single [OpenGateway](https://opengateway.ai/) key, lets you ask other models, generate speech and transcribe audio, and work with images, video, decisions, embeddings, and balance checks. It installs directly as an Antigravity plugin, and also works in other apps that support stdio MCP.

> About OpenGateway: https://opengateway.ai/?ref=EY8ZB6QM — this is a referral link. My share is 0%, and the referrer takes 100% with this code.

- Locally it runs only on your own computer over stdio. There is also a public hosted
  endpoint where you bring your own key (see below); it holds no key of its own.
- All you need is Python 3.9 or later; no additional packages to install.
- This is not an official OpenGateway product.

## Installing in Antigravity

1. Download and install it from a terminal.

   ```bash
   git clone https://github.com/human30/opengateway-mcp ~/opengateway-mcp
   agy plugin install ~/opengateway-mcp
   ```

2. In Antigravity, go to **Plugins > Installed**, enable OpenGateway, and enter your OpenGateway API key in the window that appears. Do not paste your key into the chat.
3. In a new conversation, try asking "Tell me my OpenGateway balance." This is a free lookup.

If you don't have the `agy` command, you can put the folder in place directly instead of step 1.

```bash
git clone https://github.com/human30/opengateway-mcp ~/.gemini/config/plugins/opengateway
```

To update, run `git -C ~/opengateway-mcp pull` and run the install command again. On Windows, if there is no `python3` command, change `python3` to `python` in `mcp_config.json`.

By default, Antigravity asks for permission every time a tool is used. If you only want the free lookups to run without asking, allow just those tools.

## What it can do

All costs come out of your OpenGateway balance. Prices are as seen on OpenGateway's model page on 2026-12-26 (on 2026-12-29 for `opengateway_chat`) and may change.

| What you want to do | Tool | Cost |
| --- | --- | --- |
| Ask another model, or several at once (with images, text files and web search) | `opengateway_chat` | Per token. The default model `deepseek/deepseek-v4.1-flash-eco` costs $0.03 input and $0.12 output per 1 million tokens (90% off; the list price is $0.30 and $1.20). A web search costs $0.007 more each with the default model and $0.010 with GPT-6 Luna |
| Turn text into speech | `opengateway_text_to_speech` | $10 per 1 million characters |
| Turn a recording into text | `opengateway_transcribe` | $0.002 per minute |
| Create and edit images | `opengateway_generate_image`, `opengateway_edit_image` | $0.010 per image with the default model |
| Create video (4–15 seconds) | `opengateway_start_video`, `opengateway_video_status` | Per second: 480p $0.038, 768p $0.08, 2K $0.13 |
| Decisions (yes/no probabilities, choosing, scoring) | `opengateway_decide` | Per token, very cheap |
| Embeddings, ranking text by relevance to a question | `opengateway_embed` | Per token |
| Balance, models and prices, the actual cost of a single response | `opengateway_credits`, `opengateway_models`, `opengateway_generation_cost` | Free |

**If a model is blocked, another one answers.** `opengateway_chat` moves on to GPT-6 Luna and then Claude Haiku 5.5, both at $0.10 input and $0.50 output per 1 million tokens, three to four times the default model's price. The answer says which model it came from and at what price. For a web search only GPT-6 Luna stands in, because Claude Haiku's page names no search price. It moves on only when the first model was refused, never when your request itself was, and a name you mistyped stays an error that lists similar names. To allow no stand-in, say so ("only with this model"), or set `OPENGATEWAY_CHAT_FALLBACKS` to `none`.

**You can ask several models at once.** Say "ask GPT-6 Luna and Claude Haiku the same thing and compare" and up to five models answer at the same time, their answers under each other. Each of them is billed, and the result shows the total, or what is known of it and what is missing. If one fails, you still get the others, and nobody stands in for it.

**You can carry on a chat.** Say "ask that model again" and the earlier questions and answers go out once more with the new one, because models remember nothing by themselves. So a long chat costs more input each time, but models charge less for what is still in their cache. OpenGateway documents five minutes for that; Eco still had it after 58 minutes when we measured on 2026-12-25. The result shows how many tokens came from the cache. Changing the model, the reasoning effort or web search starts the cache over. Chats are kept on your computer for 24 hours, see [below](#how-it-protects-your-money-and-files).

**You can see the price first.** Say "just show me the price" and every paid tool returns the price without sending anything (`estimate_only`). Chat can only be estimated for the input, because nobody knows the length of the answer in advance; with a token limit it also shows the most it can cost. For several models you get the total. Nobody can know beforehand what comes from the cache, so the price of carrying on a chat is the one without it.

**Live (real-time voice conversation) is not supported.** OpenGateway's model list and API documentation have no real-time endpoint. Chaining transcription, chat, and speech generation together gives you a turn-by-turn conversation, but it isn't live.

## How it protects your money and files

- **If it's uncertain whether you were charged, it doesn't resend.** It only retries automatically when the response clearly says the request was rejected before it started. If the connection drops or the response looks wrong, you may already have been charged, so check your history on OpenGateway first.
- **Cancelling stops the next charge.** The response to a request already sent is received in full for as long as the server stays alive. If you make the same request on the same server within an hour, it returns the not-yet-delivered result. For tools other than video, this record disappears when the server restarts.
- **Video orders are recorded before they're sent.** On the same computer, if the data folder, API address, and key are the same, the same video is sent only once even if ordered from multiple apps at the same time. If the settings (including defaults), description, and input image contents are the same, duplicates are blocked for 24 hours. Use `new_take=true` only when you want to pay again to make one more.
- **Only real media files are uploaded.** For images, audio and video it looks at the content, not the name, so a renamed key file or `.env` doesn't go out.
- **Text files are checked for secrets.** The `files` of `opengateway_chat` can be any text up to 4 MiB in total. It refuses key files, `.env`, credential files, folders like `.ssh` and `.config`, and any text with a private key or your OpenGateway key in it. It can't recognise a password in an ordinary document, so check what you hand over.
- **Chats stay on your computer.** So that you can carry them on, your questions, pictures and the answers are kept in the `conversations` folder inside the plugin's data folder, readable only by you, for 24 hours after the last answer. Older ones are deleted the next time the server starts or you chat. `OPENGATEWAY_KEEP_CHATS=off` keeps none.
- **Existing files are never overwritten.** It also doesn't save into system folders or folders like `.ssh`.
- **Your key is sent only to OpenGateway.** It isn't left in logs, responses, or saved files, and if a video file is on another server, the request to that server is made without the key.

Results are saved in `outputs` inside the plugin's data folder, and the response includes the full path. If you want them in your working folder, just say so.

### Resuming a video order

Calling `opengateway_video_status` with no arguments shows your 10 most recent orders. Fetching again with a `job_id` is free. `unconfirmed` means it's not yet known whether the order was sent or charged. You can't retrieve a video with the temporary number shown. If you closed the app while ordering, only order again after checking your history.

Order records are stored in SQLite under `jobs` in `PLUGIN_DATA` (default `~/.opengateway-mcp`). If the key and API address differ, the list and the scope of duplicate checking differ too. Old JSON records don't say which key ordered them, so they aren't included in the list and are only checked for duplicates for one day. If you have an old job number, look it up with the original key. If you delete the records or order from another computer, duplicates can't be blocked.

## Using it in other apps

In any app that supports stdio MCP, add it like this.

```json
{
  "mcpServers": {
    "opengateway": {
      "command": "python3",
      "args": ["/path/to/opengateway-mcp/scripts/server.py"],
      "env": { "OPENGATEWAY_API_KEY": "YOUR_OPENGATEWAY_API_KEY" }
    }
  }
}
```

Many apps only wait 60 seconds for a single tool, so if there's a timeout setting, it's best to raise it to 10 minutes.

| Environment variable | Meaning |
| --- | --- |
| `OPENGATEWAY_API_KEY` | Required. Only the model list can be viewed without a key. |
| `OPENGATEWAY_OUTPUT_DIR` | Folder where results are saved. Default is `~/.opengateway-mcp/outputs`. |
| `OPENGATEWAY_CHAT_MODEL`, `OPENGATEWAY_IMAGE_MODEL` | Default models. |
| `OPENGATEWAY_CHAT_FALLBACKS` | Who answers when a chat model is blocked: model IDs separated by commas, or `none`. |
| `OPENGATEWAY_KEEP_CHATS` | `off` keeps no chats, so none can be carried on. |
| `OPENGATEWAY_BASE_URL` | Only when using a different address. |

## Hosted endpoint (bring your own key)

A public instance runs at `https://og-mcp.vamp.workers.dev/mcp` as a Cloudflare Worker
(Streamable HTTP, source in `worker/`). No home server is involved. It holds **no
OpenGateway key of its own**: send your own key with every request, and everything is
billed to that key's balance. Tool calls without a key are rejected; discovery
(`initialize`, `tools/list`) works without one.

```json
{
  "mcpServers": {
    "opengateway": {
      "url": "https://og-mcp.vamp.workers.dev/mcp",
      "headers": { "Authorization": "Bearer YOUR_OPENGATEWAY_API_KEY" }
    }
  }
}
```

`X-OpenGateway-Key: <key>` works instead of the Bearer header. Keys are kept only in
memory, never logged or saved, and are sent only to `apis.opengateway.ai`. On the hosted
server there are no file paths: media goes in as base64 data URLs and results (text,
audio, images, video, embeddings) come back inline, so `save_to` and `files` are not
available. It keeps no chats either, so `conversation` is not. Everything else, web search,
several models at once and stand-in models included, works the same.
Requests are rate-limited per IP.

Clients that only accept OAuth (Gemini web custom apps, ChatGPT/Claude web
connectors) can connect to the same URL with OAuth: add
`https://og-mcp.vamp.workers.dev/mcp` as a custom connector/app, and when the
authorize page opens, paste your own OpenGateway API key once. The key is
encrypted into the issued token and is not stored on the server; every call is
billed to that key. Revoke the key at OpenGateway to disconnect.

To host your own instance, deploy `worker/` with Wrangler, or run the Python
server the same way:

```bash
python3 scripts/server.py --http --host 127.0.0.1 --port 8317
```

Hosted mode ignores `OPENGATEWAY_API_KEY` and `OPENGATEWAY_BASE_URL` from the
environment, so a key left in the server's env is never spent. Local stdio use
is unchanged.

## Code

It's in `scripts/opengateway_mcp`. `mcp_stdio.py` (MCP protocol), `web.py` (HTTP), `files.py` (file protection), `once.py` (double-charge prevention), and `jobs.py` (job records) don't know anything about OpenGateway, so they can be copied as-is into another MCP server. `api.py` (requests and pricing), `chat.py` (chat requests, stand-in models, web search), `talks.py` (chats that can be carried on), `schemas.py` (tool descriptions and input formats), `tools.py` (tool execution), `hosted.py` (what the hosted servers publish differently), and `video_orders.py` (video ordering and recovery) are OpenGateway-specific.

```bash
python3 -m unittest discover -s tests
node --test tests/worker.test.mjs tests/worker-oauth.test.mjs
```

The tests use only a fake server, so they cost nothing. It supports both the MCP connection methods from 2024-11-05 through 2025-11-25 and the new method from 2026-07-28.

MIT License.
