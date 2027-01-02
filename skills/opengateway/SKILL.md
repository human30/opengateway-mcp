---
name: opengateway
description: How to use the OpenGateway tools well. Use when the user asks for speech from text (TTS, 음성 만들기), a transcript (STT, 받아쓰기), an image or video (이미지, 영상), a second opinion from another model or a comparison of several (비교), a yes/no or score judgment (디시전), embeddings or text ranking (임베딩), or their OpenGateway balance or prices (잔액, 가격).
---

# OpenGateway

The tools of this plugin's MCP server run on the user's own OpenGateway balance, in US dollars.

## Which tool

| The user wants | Tool | Cost |
| --- | --- | --- |
| Another model's answer | `opengateway_chat` | per token |
| The same with a web search or text files | `opengateway_chat` with `web_search: true` or `files` | per token, and per search |
| Several models' answers, to compare | `opengateway_chat` with `models` | per token, for each model |
| To go on with an earlier chat | `opengateway_chat` with `conversation` | per token, earlier turns included |
| Speech from text | `opengateway_text_to_speech` | per character |
| Text from a recording | `opengateway_transcribe` | per minute |
| A new picture | `opengateway_generate_image` | per image or token |
| A changed or combined picture | `opengateway_edit_image` | per image or token |
| A video | `opengateway_start_video`, then `opengateway_video_status` | per second |
| Sorting, moderation, scoring | `opengateway_decide` | per token, very cheap |
| Vectors, or the best match in a list | `opengateway_embed` | per token |
| Balance, prices, the cost of one answer | `opengateway_credits`, `opengateway_models`, `opengateway_generation_cost` | free |

## Money

- Before a video, and before more than about ten paid calls in a row, tell the user what it will
  cost and wait for their yes. Get the price from the same call with `estimate_only: true`, which
  sends nothing, or from `opengateway_models`. Don't quote prices from memory.
- When a paid call fails or times out, read the message first. If it says the request may already
  have been billed, tell the user instead of repeating it.
- A cancelled or timed-out call still runs to its end. Repeating the *same* call picks up its
  result without paying again. After a restart, look in the outputs folder.

## When a model is blocked

`opengateway_chat` asks DeepSeek V4.1 Eco unless you name a `model`. If the asked model is blocked
or busy, another one answers: GPT-6 Luna, or else Claude Haiku 5.5. Both cost three to four times
what Eco does. When the result holds `instead_of`, tell the user which model answered. Pass
`fallbacks` to choose other stand-ins, or an empty list when only that very model will do.

## Several models, and going on

- `models` asks two to five models the same thing at once. Every one is billed, so say so before you
  ask dear ones. Tell the user where the answers differ instead of repeating them all. When any
  charge or price is missing, `cost_complete` is `false` and the result reports
  `known_subtotal_cost_usd` or `estimated_known_subtotal_cost_usd` with `unknown_costs` (or
  `unpriced_models` on `estimate_only`) instead of a full total; don't present a subtotal as the
  full cost.
- Every answer comes with a `conversation` value. When the user wants to go on with that model, pass
  the value of the latest answer and only the new question. Don't repeat what was said, and leave
  the model, `reasoning_effort` and `web_search` as they were, or the cheaper cache starts over;
  `tokens_cached` shows what it saved. In a comparison each answer has its own value.
- Chats are kept for 24 hours. If one is gone, start anew and put what matters into the prompt.

## Web search

`web_search: true` lets the model search first; the result lists its `sources`. Each search costs
extra: $0.007 with Eco, $0.010 with GPT-6 Luna on 2026-12-29. Use it when the user asks for it
through OpenGateway; a web search that you have built in costs them nothing here. If the note says
that nothing shows a search, don't present the answer as current.

## Files

- Give inputs as absolute local paths. Web addresses are refused, so download the file first.
- `files` puts text files under the prompt. Files that look like they hold secrets are refused, but a
  password in an ordinary file can't be recognised, so pass only what the job needs.
- Pass `save_to` with an absolute folder in the workspace when the result belongs to the project.
- Results come back as paths. Show the user the file, not a description of it. Set
  `preview: true` only when you need to look at a picture yourself.

## Video

1. Agree on the price, then call `opengateway_start_video` once.
2. Call `opengateway_video_status` with the `job_id`. It waits up to `wait_seconds` and saves the
   file when it is ready. Repeat until then; this is free.
3. If the conversation ended in between, `opengateway_video_status` without a `job_id` lists the
   orders. Never order the same video again to "refresh" it.

## Judgments

`opengateway_decide` returns probabilities, not prose. Ask all questions about one text in a single
call, up to 64. Say what counts as yes and no when it could be read two ways.

## Not possible

OpenGateway has no realtime or live voice model. For a spoken exchange in turns, chain
`opengateway_transcribe`, `opengateway_chat` and `opengateway_text_to_speech`; it is not live.
