---
name: opengateway
description: How to use the OpenGateway tools well. Use when the user asks for speech from text (TTS, 음성 만들기), a transcript (STT, 받아쓰기), an image or video (이미지, 영상), a second opinion from another model, a yes/no or score judgment (디시전), embeddings or text ranking (임베딩), or their OpenGateway balance or prices (잔액, 가격).
---

# OpenGateway

The tools of this plugin's MCP server run on the user's own OpenGateway balance, in US dollars.

## Which tool

| The user wants | Tool | Cost |
| --- | --- | --- |
| Another model's answer | `opengateway_chat` | per token |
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
  cost and wait for their yes. Take prices from `opengateway_models`, not from memory.
- When a paid call fails or times out, read the message first. If it says the request may already
  have been billed, tell the user instead of repeating it.
- A cancelled or timed-out call still runs to its end. Repeating the *same* call picks up its
  result without paying again. After a restart, look in the outputs folder.

## Files

- Give inputs as absolute local paths. Web addresses are refused, so download the file first.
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
