// OpenGateway MCP on Cloudflare Workers: Streamable HTTP, bring-your-own-key.
// This Worker holds NO OpenGateway key. Every tools/call must carry the
// caller's own key (Authorization: Bearer, or X-OpenGateway-Key); keyless
// tool calls are rejected and nothing is billed to the host. Keys are used
// only for that request's upstream call to apis.opengateway.ai, never logged
// or stored. Tool definitions come from tools.json, generated from the
// Python server's schemas (scripts/opengateway_mcp/schemas.py).
import TOOLS from "./tools.json" with { type: "json" };

const BASE = "https://apis.opengateway.ai/v1";
const VERSION = "0.1.0";
const LEGACY = ["2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"];
const MODERN = ["2026-07-28"];
const MAX_BODY = 48 * 1024 * 1024;
const MAX_IMAGE = 20 * 1024 * 1024;
const MAX_IMAGES_TOTAL = 32 * 1024 * 1024;
const MAX_AUDIO = 64 * 1024 * 1024;
const MAX_VIDEO_INLINE = 32 * 1024 * 1024;
const RATE_PER_MINUTE = 60;
const INSTRUCTIONS =
  "OpenGateway tools over hosted MCP: chat with many models, text to speech, transcription, " +
  "images, video, judgments, embeddings, balance and prices. This server holds no key; " +
  "everything runs on the balance of the key sent with the request.\n" +
  "- Tools marked BILLED spend money from that key's balance. Tell the user the price before a video or a large batch.\n" +
  "- After an error or a timeout, read the message before trying again: a request may already have been billed.\n" +
  "- Media goes in as base64 data URLs and results come back inline; there are no file paths.\n" +
  "- Video takes minutes: opengateway_start_video returns a job_id, opengateway_video_status fetches the result. Never start the same video twice.\n" +
  "- There is no live voice or realtime model on OpenGateway.";

const DEFAULTS = {
  chat: "openai/gpt-6-luna",
  image: "sionic-ai/flux-3-image-klein",
  tts: "sionic-ai/qwen3-tts-1.7b",
  stt: "sionic-ai/qwen3-asr-1.7b",
  video: "minimax/MiniMax-H3",
  decideText: "sionic-ai/decider-4b",
  decideImage: "sionic-ai/jev-omni",
  embed: "sionic-ai/comsat-embed-ko-8b-preview",
};
const VIDEO_SIZES = {
  "16:9": { "480p": "832x468", "768p": "1344x756", "2K": "2560x1440" },
  "9:16": { "480p": "468x832", "768p": "756x1344", "2K": "1440x2560" },
  "1:1": { "480p": "480x480", "768p": "768x768", "2K": "1440x1440" },
  "4:3": { "480p": "640x480", "768p": "1024x768", "2K": "1920x1440" },
  "3:4": { "480p": "480x640", "768p": "768x1024", "2K": "1440x1920" },
  "21:9": { "480p": "1120x480", "768p": "1792x768", "2K": "3360x1440" },
};
const ENDPOINTS = {
  chat: ["chat_completions", "responses"],
  text_to_speech: ["audio_speech"],
  transcription: ["audio_transcriptions"],
  image: ["images_generations"],
  image_edit: ["images_edits"],
  video: ["videos"],
  decision: ["decisions"],
  embedding: ["embeddings"],
};
const UNIT_PRICES = {
  "sionic-ai/qwen3-tts-1.7b": "$10 per 1M characters",
  "sionic-ai/qwen3-asr-1.7b": "$0.002 per minute of audio",
  "sionic-ai/flux-3-image-klein": "$0.010 per image",
  "sionic-ai/sensenova-u1.6": "$0.030 per image",
};

class ToolError extends Error {}
const text = (v) => ({ type: "text", text: typeof v === "string" ? v : JSON.stringify(v) });
const rpcError = (id, code, message) => ({ jsonrpc: "2.0", id, error: { code, message } });

function extractKey(request) {
  const auth = (request.headers.get("Authorization") || "").trim();
  const key = auth.toLowerCase().startsWith("bearer ")
    ? auth.slice(7).trim()
    : (request.headers.get("X-OpenGateway-Key") || "").trim();
  if (key.length < 8 || key.length > 512 || ![...key].every((c) => c >= "!" && c <= "~")) return "";
  return key;
}

async function sha256(s) {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(s));
  return [...new Uint8Array(digest)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

// Approximate per-IP rate limit via the Cache API (per colo, fixed minute window).
async function rateLimited(ip) {
  try {
    const window = Math.floor(Date.now() / 60000);
    const cacheKey = new Request(`https://og-mcp.internal/rate/${encodeURIComponent(ip)}/${window}`);
    const cache = caches.default;
    const hit = await cache.match(cacheKey);
    const count = hit ? parseInt(await hit.text(), 10) || 0 : 0;
    if (count >= RATE_PER_MINUTE) return true;
    await cache.put(cacheKey, new Response(String(count + 1), {
      headers: { "Cache-Control": "max-age=120" },
    }));
    return false;
  } catch {
    return false;
  }
}

// --- media -------------------------------------------------------------------
function sniff(raw) {
  const head = [...raw.slice(0, 12)].map((b) => String.fromCharCode(b)).join("");
  if (raw[0] === 0x89 && head.startsWith("\x89PNG")) return "image/png";
  if (raw[0] === 0xff && raw[1] === 0xd8) return "image/jpeg";
  if (head.startsWith("GIF8")) return "image/gif";
  if (head.startsWith("RIFF") && head.slice(8) === "WEBP") return "image/webp";
  if (head.startsWith("RIFF") && head.slice(8) === "WAVE") return "audio/wav";
  if (head.startsWith("ID3") || (raw[0] === 0xff && (raw[1] & 0xe0) === 0xe0)) return "audio/mpeg";
  if (head.startsWith("fLaC")) return "audio/flac";
  if (head.startsWith("OggS")) return "audio/ogg";
  if (head.slice(4, 8) === "ftyp") return "video/mp4";
  return "";
}

function loadMedia(ref, kinds, maxBytes) {
  const value = String(ref || "").trim();
  if (!value.toLowerCase().startsWith("data:"))
    throw new ToolError("On the hosted server, pass media as a base64 data URL; server file paths are not read.");
  const comma = value.indexOf(",");
  if (comma < 0 || !value.slice(0, comma).toLowerCase().endsWith(";base64"))
    throw new ToolError("Only base64 data URLs are accepted.");
  let raw;
  try {
    const bin = atob(value.slice(comma + 1));
    raw = Uint8Array.from(bin, (c) => c.charCodeAt(0));
  } catch {
    throw new ToolError("The data URL is not valid base64.");
  }
  if (raw.length > maxBytes) throw new ToolError(`Media is larger than ${maxBytes / 1048576} MiB.`);
  const mime = sniff(raw);
  if (!mime || !kinds.some((k) => mime.startsWith(k)))
    throw new ToolError(`That is not a supported ${kinds.join("/")} file, so it was not sent.`);
  const ext = { "image/png": "png", "image/jpeg": "jpg", "image/gif": "gif", "image/webp": "webp",
    "audio/mpeg": "mp3", "audio/wav": "wav", "audio/flac": "flac", "audio/ogg": "ogg",
    "video/mp4": "mp4" }[mime] || "bin";
  return { raw, mime, name: `media.${ext}` };
}

function dataUrls(refs) {
  let total = 0;
  return (refs || []).map((ref) => {
    const { raw, mime } = loadMedia(ref, ["image/"], MAX_IMAGE);
    total += raw.length;
    if (total > MAX_IMAGES_TOTAL) throw new ToolError("All images together may be at most 32 MiB.");
    return `data:${mime};base64,${b64encode(raw)}`;
  });
}

function b64encode(raw) {
  let bin = "";
  for (let i = 0; i < raw.length; i += 0x8000)
    bin += String.fromCharCode(...raw.subarray(i, i + 0x8000));
  return btoa(bin);
}

// --- upstream ----------------------------------------------------------------
class Api {
  constructor(key) { this.key = key; }
  redact(s) { return this.key ? String(s).split(this.key).join("[API key]") : String(s); }
  async fetch(path, init = {}, timeoutMs = 120000) {
    let reply;
    try {
      reply = await fetch(BASE + path, {
        ...init,
        headers: { Accept: "*/*", Authorization: `Bearer ${this.key}`, ...(init.headers || {}) },
        signal: AbortSignal.timeout(timeoutMs),
      });
    } catch (e) {
      throw new ToolError(`OpenGateway could not be reached (${e.name}). It may already have been billed; check before repeating.`);
    }
    return reply;
  }
  async failure(reply, paid = true) {
    let code = "", message = "no explanation";
    try {
      const payload = await reply.json();
      const err = payload && payload.error;
      if (err && typeof err === "object") { code = err.code || err.type || ""; message = err.message || message; }
      else if (err) message = String(err);
    } catch { /* keep defaults */ }
    const hints = {
      invalid_api_key: "The key is wrong, disabled or deleted; the user must enter a valid one.",
      model_access_denied: "This key may not use that model; allow it in the OpenGateway console or choose one from opengateway_models.",
      insufficient_balance: "The balance is used up; opengateway_credits shows it.",
    };
    let said = `OpenGateway answered HTTP ${reply.status}${code ? ` (${code})` : ""}: ${this.redact(message).slice(0, 400)}`;
    if (hints[code]) said += ` ${hints[code]}`;
    if (paid && ![400, 401, 402, 403, 404, 405, 413, 415, 422].includes(reply.status))
      said += " It was not sent again, because it may already have been billed.";
    return new ToolError(said);
  }
  async getJson(path) {
    const reply = await this.fetch(path, {}, 30000);
    if (!reply.ok) throw await this.failure(reply, false);
    return reply.json();
  }
  async postJson(path, body) {
    const reply = await this.fetch(path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    if (!reply.ok) throw await this.failure(reply);
    return reply;
  }
  async models(publicCatalog = false) {
    const cache = caches.default;
    const cacheKey = new Request(
      `https://og-mcp.internal/models/${publicCatalog ? "public" : await sha256(this.key)}`);
    const hit = await cache.match(cacheKey).catch(() => null);
    if (hit) return hit.json();
    const reply = publicCatalog
      ? await fetch(BASE + "/models", { signal: AbortSignal.timeout(30000) })
      : await this.fetch("/models", {}, 30000);
    if (!reply.ok) throw await this.failure(reply, false);
    const payload = await reply.json();
    const items = (payload.data || []).filter((m) => m && m.id);
    await cache.put(cacheKey, new Response(JSON.stringify(items), {
      headers: { "Cache-Control": "max-age=300", "Content-Type": "application/json" },
    })).catch(() => {});
    return items;
  }
}

// Duplicate-payment guard: same key + same paid request within an hour
// returns the first result instead of billing again (per colo, best effort).
async function dedupe(api, tool, args, work) {
  const digest = await sha256(api.key + "\n" + tool + "\n" + JSON.stringify(args));
  const cacheKey = new Request(`https://og-mcp.internal/paid/${digest}`);
  const cache = caches.default;
  const hit = await cache.match(cacheKey).catch(() => null);
  if (hit) {
    const saved = await hit.json();
    return [...saved, text("This is the answer to the same request made a moment ago; it was not billed again.")];
  }
  const result = await work();
  await cache.put(cacheKey, new Response(JSON.stringify(result), {
    headers: { "Cache-Control": "max-age=3600", "Content-Type": "application/json" },
  })).catch(() => {});
  return result;
}

function priceText(model) {
  const pricing = model.pricing || {};
  const seconds = pricing.video_per_second;
  if (seconds && Object.keys(seconds).length)
    return Object.entries(seconds).map(([size, p]) => `$${p} per second at ${size}`).join(", ");
  const prompt = parseFloat(pricing.prompt) || 0, completion = parseFloat(pricing.completion) || 0;
  if (prompt || completion) {
    let s = `$${(prompt * 1e6).toFixed(4).replace(/0+$/, "").replace(/\.$/, "")} in`;
    if (completion) s += `, $${(completion * 1e6).toFixed(4).replace(/0+$/, "").replace(/\.$/, "")} out`;
    return s + " per 1M tokens" + (pricing.discount_percent ? ` (${pricing.discount_percent}% off included)` : "");
  }
  return UNIT_PRICES[model.id] || `not in the catalog; see https://opengateway.ai/models/${model.id}`;
}

function requiredText(args, name) {
  const v = String(args[name] || "");
  if (!v.trim()) throw new ToolError(`${name} must not be empty.`);
  return v;
}

// --- tools -------------------------------------------------------------------
const HANDLERS = {
  async opengateway_chat(api, args) {
    const prompt = requiredText(args, "prompt");
    const model = args.model || DEFAULTS.chat;
    const images = dataUrls(args.images);
    return dedupe(api, "chat", args, async () => {
      const catalog = await api.models().catch(() => []);
      const entry = catalog.find((m) => m.id === model) || {};
      const endpoints = entry.endpoints || ["chat_completions"];
      const useResponses = !endpoints.includes("chat_completions") && endpoints.includes("responses");
      const build = (responses) => {
        const body = { model, stream: true };
        if (args.temperature != null) body.temperature = args.temperature;
        if (responses) {
          const parts = images.map((url) => ({ type: "input_image", image_url: url }));
          parts.push({ type: "input_text", text: prompt });
          body.input = [{ type: "message", role: "user", content: parts }];
          if (args.system) body.instructions = args.system;
          if (args.max_output_tokens) body.max_output_tokens = args.max_output_tokens;
          if (args.reasoning_effort) body.reasoning = { effort: args.reasoning_effort };
          if (args.json) body.text = { format: { type: "json_object" } };
          return ["/responses", body];
        }
        let content = prompt;
        if (images.length) {
          content = images.map((url) => ({ type: "image_url", image_url: { url } }));
          content.push({ type: "text", text: prompt });
        }
        body.messages = [{ role: "user", content }];
        if (args.system) body.messages.unshift({ role: "system", content: args.system });
        body.stream_options = { include_usage: true };
        if (args.max_output_tokens) body.max_completion_tokens = args.max_output_tokens;
        if (args.reasoning_effort) body.reasoning_effort = args.reasoning_effort;
        if (args.json) body.response_format = { type: "json_object" };
        return ["/chat/completions", body];
      };
      let [path, body] = build(useResponses);
      let reply = await api.postJson(path, body);
      let answer = "", usage = null, generationId = null;
      const raw = await reply.text();
      for (const line of raw.split("\n")) {
        const trimmed = line.trim();
        if (!trimmed.startsWith("data:")) continue;
        const data = trimmed.slice(5).trim();
        if (!data || data === "[DONE]") continue;
        let event;
        try { event = JSON.parse(data); } catch { continue; }
        generationId = event.id || generationId;
        if (event.usage) usage = event.usage;
        const delta = event.choices?.[0]?.delta?.content;
        if (typeof delta === "string") answer += delta;
        if (event.type === "response.output_text.delta" && typeof event.delta === "string")
          answer += event.delta;
        if (event.response?.usage) usage = event.response.usage;
      }
      if (!answer && raw.trim().startsWith("{")) {
        try {
          const payload = JSON.parse(raw);
          answer = payload.choices?.[0]?.message?.content || payload.output_text || "";
          usage = payload.usage || usage;
          generationId = payload.id || generationId;
        } catch { /* leave empty */ }
      }
      answer = api.redact(answer);
      const details = { model, usage, generation_id: generationId };
      if (answer.length > 1000000) {
        details.note = `${answer.length} characters; truncated at 1000000 here.`;
        answer = answer.slice(0, 1000000);
      }
      return [text(answer || "(The model returned no text.)"), text(details)];
    });
  },

  async opengateway_text_to_speech(api, args) {
    const words = requiredText(args, "text");
    return dedupe(api, "speech", args, async () => {
      const body = {
        model: args.model || DEFAULTS.tts,
        voice: args.voice || (/[\uac00-\ud7a3]/.test(words) ? "sohee"
          : /[\u3040-\u30ff]/.test(words) ? "ono_anna"
          : /[\u4e00-\u9fff]/.test(words) ? "vivian" : "ryan"),
        language: args.language || "Auto",
        input: words,
        response_format: args.format || "mp3",
      };
      if (args.speed != null && args.speed !== 1) body.speed = args.speed;
      const reply = await api.postJson("/audio/speech", body);
      const raw = new Uint8Array(await reply.arrayBuffer());
      const mime = sniff(raw);
      if (!mime.startsWith("audio/")) throw new ToolError("No audio came back; it may already have been billed.");
      return [
        { type: "audio", data: b64encode(raw), mimeType: mime },
        text({ model: body.model, voice: body.voice, characters: words.length }),
      ];
    });
  },

  async opengateway_transcribe(api, args) {
    const { raw, mime, name } = loadMedia(args.audio, ["audio/", "video/"], MAX_AUDIO);
    return dedupe(api, "transcribe", { ...args, audio: await sha256(b64encode(raw.slice(0, 65536))) + raw.length }, async () => {
      const form = new FormData();
      form.set("model", args.model || DEFAULTS.stt);
      if (args.language) form.set("language", args.language);
      if (args.prompt) form.set("prompt", args.prompt);
      form.set("file", new Blob([raw], { type: mime }), name);
      const reply = await api.fetch("/audio/transcriptions", { method: "POST", body: form });
      if (!reply.ok) throw await api.failure(reply);
      const payload = await reply.json();
      if (typeof payload.text !== "string") throw new ToolError("It had no transcript; it may already have been billed.");
      const words = api.redact(payload.text);
      return [text({ model: form.get("model"), characters: words.length, text: words })];
    });
  },

  async opengateway_generate_image(api, args) { return imageTool(api, args, []); },
  async opengateway_edit_image(api, args) {
    const sources = (args.images || []).map((ref) => loadMedia(ref, ["image/"], MAX_IMAGE));
    if (sources.reduce((n, s) => n + s.raw.length, 0) > MAX_IMAGES_TOTAL)
      throw new ToolError("All images together may be at most 32 MiB.");
    return imageTool(api, args, sources);
  },

  async opengateway_start_video(api, args) {
    const prompt = requiredText(args, "prompt");
    const ratio = args.aspect_ratio || "16:9", resolution = args.resolution || "768p";
    const seconds = args.seconds || 6;
    const model = args.model || DEFAULTS.video;
    const size = (VIDEO_SIZES[ratio] || {})[resolution];
    if (!size) throw new ToolError("Unknown aspect_ratio/resolution combination.");
    const image = args.image ? loadMedia(args.image, ["image/"], MAX_IMAGE) : null;
    const work = async () => {
      let reply;
      if (image) {
        const form = new FormData();
        form.set("model", model); form.set("prompt", prompt);
        form.set("seconds", String(seconds)); form.set("size", size);
        form.set("input_reference", new Blob([image.raw], { type: image.mime }), image.name);
        reply = await api.fetch("/videos", { method: "POST", body: form });
      } else {
        reply = await api.postJson("/videos", { model, prompt, seconds, size });
      }
      if (!reply.ok) throw await api.failure(reply);
      const payload = await reply.json();
      if (!payload.id) throw new ToolError("It had no usable job ID; it may already have been billed.");
      return [text({
        job_id: payload.id, status: payload.status || "queued", model, seconds, resolution,
        next: "Rendering takes minutes. Call opengateway_video_status with this job_id; never start the same video again.",
      })];
    };
    return args.new_take ? work() : dedupe(api, "video", args, work);
  },

  async opengateway_video_status(api, args) {
    const jobId = String(args.job_id || "").trim();
    if (!jobId) throw new ToolError("Give the job_id from opengateway_start_video (the hosted server keeps no order list).");
    if (!/^[A-Za-z0-9_-][A-Za-z0-9_.:-]{0,255}$/.test(jobId)) throw new ToolError("Invalid video job ID.");
    const deadline = Date.now() + Math.min(args.wait_seconds ?? 45, 120) * 1000;
    let job = null, status = "unknown";
    while (true) {
      const reply = await api.fetch(`/videos/${encodeURIComponent(jobId)}`, {}, 30000);
      if (reply.ok) {
        job = await reply.json();
        status = String(job.status || "unknown").toLowerCase();
      } else if (![408, 425, 429].includes(reply.status) && reply.status < 500) {
        throw await api.failure(reply, false);
      }
      if (["completed", "succeeded", "failed", "cancelled", "canceled", "expired"].includes(status)) break;
      if (Date.now() >= deadline) break;
      await new Promise((r) => setTimeout(r, Math.min(6000, Math.max(500, deadline - Date.now()))));
    }
    if (!job) throw new ToolError("OpenGateway doesn't answer about this job right now. Try again later.");
    if (["failed", "cancelled", "canceled", "expired"].includes(status)) {
      const reason = (job.error && job.error.message) || job.error || "no reason given";
      throw new ToolError(`The video job ended as ${status}: ${api.redact(reason)}`);
    }
    if (!["completed", "succeeded"].includes(status))
      return [text({ job_id: jobId, status, progress: job.progress ?? null,
        next: "Still rendering. Ask again in a minute; don't start it again." })];
    const reply = await api.fetch(`/videos/${encodeURIComponent(jobId)}/content`, {}, 120000);
    if (!reply.ok) throw await api.failure(reply, false);
    const raw = new Uint8Array(await reply.arrayBuffer());
    if (raw.length > MAX_VIDEO_INLINE)
      throw new ToolError("The finished video is larger than the hosted inline limit (32 MiB); fetch it with the local server and the same key and job_id.");
    if (sniff(raw) !== "video/mp4") throw new ToolError("Not an MP4. Check the same job_id later; do not reorder.");
    return [
      { type: "resource", resource: { uri: `opengateway://video/${jobId}.mp4`, mimeType: "video/mp4", blob: b64encode(raw) } },
      text({ job_id: jobId, status }),
    ];
  },

  async opengateway_decide(api, args) {
    const content = requiredText(args, "content");
    let state;
    try { state = JSON.parse(content); } catch { state = content; }
    const images = dataUrls(args.images);
    const frames = dataUrls(args.video_frames);
    return dedupe(api, "decide", args, async () => {
      const body = {
        model: args.model || (images.length || frames.length ? DEFAULTS.decideImage : DEFAULTS.decideText),
        state,
        questions: args.questions,
      };
      if (images.length) body.images = images;
      if (frames.length) body.videos = [{ frames, fps: args.fps || 1.0 }];
      const reply = await api.postJson("/decisions", body);
      const payload = await reply.json();
      if (!payload.answers || typeof payload.answers !== "object")
        throw new ToolError("It had no answers; it may already have been billed.");
      return [text({ answers: payload.answers, model: payload.model || body.model, usage: payload.usage || {} })];
    });
  },

  async opengateway_embed(api, args) {
    const { texts, query, documents } = args;
    if (texts && (query || documents)) throw new ToolError("Give either texts, or query with documents, not both.");
    if (!texts && !(query && documents)) throw new ToolError("Give texts to embed, or query with documents to rank them.");
    const model = args.model || DEFAULTS.embed;
    return dedupe(api, "embed", args, async () => {
      const vectors = async (input, kind) => {
        const out = [];
        for (let i = 0; i < input.length; i += 128) {
          const body = { model, input: input.slice(i, i + 128), input_type: kind };
          if (args.dimensions) body.dimensions = args.dimensions;
          const reply = await api.postJson("/embeddings", body);
          const payload = await reply.json();
          const items = [...(payload.data || [])].sort((a, b) => a.index - b.index);
          if (items.length !== body.input.length)
            throw new ToolError("The vectors had an unexpected form; it may already have been billed.");
          out.push(...items.map((item) => item.embedding));
        }
        return out;
      };
      if (texts) {
        const found = await vectors(texts, args.input_type || "document");
        return [text({ count: found.length, model, dimensions: found[0]?.length,
          data: found.map((embedding, index) => ({ index, embedding })) })];
      }
      const asked = (await vectors([query], "query"))[0];
      const found = await vectors(documents, "document");
      const cosine = (a, b) => {
        let dot = 0, na = 0, nb = 0;
        for (let i = 0; i < a.length; i++) { dot += a[i] * b[i]; na += a[i] ** 2; nb += b[i] ** 2; }
        return dot / (Math.sqrt(na) * Math.sqrt(nb) || 1);
      };
      const ranking = documents
        .map((d, index) => ({ index, score: Math.round(cosine(asked, found[index]) * 1e6) / 1e6, text: d.slice(0, 160) }))
        .sort((a, b) => b.score - a.score);
      return [text({ count: found.length, ranking: ranking.slice(0, 50), model,
        dimensions: found[0]?.length, query_embedding: asked,
        data: found.map((embedding, index) => ({ index, embedding })) })];
    });
  },

  async opengateway_credits(api) {
    return [text(await api.getJson("/credits"))];
  },

  async opengateway_generation_cost(api, args) {
    const id = requiredText(args, "generation_id").trim();
    for (let attempt = 0; attempt < 4; attempt++) {
      const reply = await api.fetch(`/generation?id=${encodeURIComponent(id)}`, {}, 30000);
      if (reply.ok) {
        const payload = await reply.json();
        return [text(payload.data && typeof payload.data === "object" ? payload.data : { answer: payload })];
      }
      if (reply.status !== 404 || attempt === 3) throw await api.failure(reply, false);
      await new Promise((r) => setTimeout(r, 2000));
    }
  },

  async opengateway_models(api, args) {
    const wanted = ENDPOINTS[args.use_for || ""] || [];
    const search = (args.search || "").toLowerCase();
    const rows = [];
    for (const model of await api.models(Boolean(args.whole_catalog))) {
      const endpoints = model.endpoints || [];
      if (String(model.status).toLowerCase() !== "active" || !model.id.toLowerCase().includes(search)) continue;
      if (wanted.length && !wanted.some((name) => endpoints.includes(name))) continue;
      const kinds = Object.entries(ENDPOINTS)
        .filter(([, names]) => names.some((n) => endpoints.includes(n))).map(([kind]) => kind);
      const row = { id: model.id, price: priceText(model), use_for: kinds };
      if (model.modalities?.input) row.reads = model.modalities.input;
      if (model.context_window) row.context = model.context_window;
      rows.push(row);
    }
    rows.sort((a, b) => a.id.localeCompare(b.id));
    const shown = rows.length <= 40 ? rows : rows.map((r) => ({ id: r.id, price: r.price }));
    const whose = args.whole_catalog ? "in the public catalog" : "this key may use";
    return [text([`${rows.length} models ${whose}:`, ...shown.map((r) => JSON.stringify(r))].join("\n"))];
  },
};

async function imageTool(api, args, sources) {
  const prompt = requiredText(args, "prompt");
  const sizes = { landscape: "1536x1024", square: "1024x1024", portrait: "1024x1536" };
  const size = sizes[args.size] || args.size || "1536x1024";
  if (size !== "auto" && !/^\d{2,5}x\d{2,5}$/.test(size))
    throw new ToolError("size must be landscape, square, portrait, auto or WIDTHxHEIGHT.");
  const fields = { model: args.model || DEFAULTS.image, prompt, size };
  if (args.format) fields.output_format = args.format;
  for (const k of ["quality", "background", "n"]) if (args[k]) fields[k] = args[k];
  return dedupe(api, "image", { ...args, images: undefined, src: sources.map((s) => s.raw.length) }, async () => {
    let reply;
    if (sources.length) {
      const form = new FormData();
      for (const [k, v] of Object.entries(fields)) form.set(k, String(v));
      for (const s of sources) form.append("image", new Blob([s.raw], { type: s.mime }), s.name);
      reply = await api.fetch("/images/edits", { method: "POST", body: form });
    } else {
      reply = await api.postJson("/images/generations", fields);
    }
    if (!reply.ok) throw await api.failure(reply);
    const payload = await reply.json();
    const items = (payload.data || []).filter((i) => i && (i.b64_json || i.url));
    const content = [], problems = [];
    for (const item of items) {
      try {
        let raw;
        if (item.b64_json) {
          if (String(item.b64_json).length > MAX_IMAGE * 4 / 3 + 1024) throw new Error("too large");
          const bin = atob(String(item.b64_json).split("base64,").pop());
          raw = Uint8Array.from(bin, (c) => c.charCodeAt(0));
        } else {
          const url = new URL(item.url);
          if (url.protocol !== "https:") throw new Error("not https");
          const got = await fetch(url, { signal: AbortSignal.timeout(120000) });
          if (!got.ok) throw new Error(`HTTP ${got.status}`);
          raw = new Uint8Array(await got.arrayBuffer());
        }
        const mime = sniff(raw);
        if (!mime.startsWith("image/") || raw.length > MAX_IMAGE) throw new Error("not a usable picture");
        content.push({ type: "image", data: b64encode(raw), mimeType: mime });
      } catch (e) { problems.push(api.redact(e.message)); }
    }
    if (!content.length)
      throw new ToolError(`No picture came back (${problems.join("; ") || "empty"}); it may already have been billed.`);
    const details = { model: fields.model, size: String(payload.size || size) };
    if (problems.length) details.warning = `Some items could not be fetched: ${problems.join("; ")}. Already billed; do not reorder.`;
    if (payload.usage) details.usage = payload.usage;
    return [...content, text(details)];
  });
}

// --- MCP protocol --------------------------------------------------------------
function checkArguments(schema, value, where = "arguments") {
  const kind = schema.type;
  const kinds = { string: (v) => typeof v === "string", integer: (v) => Number.isInteger(v),
    number: (v) => typeof v === "number" && Number.isFinite(v), boolean: (v) => typeof v === "boolean",
    array: Array.isArray, object: (v) => v && typeof v === "object" && !Array.isArray(v) };
  if (kind && !kinds[kind](value)) throw new ToolError(`${where} must be of type ${kind}.`);
  if (schema.enum && !schema.enum.includes(value))
    throw new ToolError(`${where} must be one of: ${schema.enum.join(", ")}.`);
  if ((kind === "integer" || kind === "number")) {
    if (schema.minimum != null && value < schema.minimum) throw new ToolError(`${where} must be at least ${schema.minimum}.`);
    if (schema.maximum != null && value > schema.maximum) throw new ToolError(`${where} must be at most ${schema.maximum}.`);
  }
  if (kind === "array") {
    if (value.length < (schema.minItems || 0)) throw new ToolError(`${where} needs at least ${schema.minItems} item(s).`);
    if (schema.maxItems != null && value.length > schema.maxItems) throw new ToolError(`${where} takes at most ${schema.maxItems} item(s).`);
    if (schema.items) value.forEach((item, i) => checkArguments(schema.items, item, `${where}[${i}]`));
  }
  if (kind === "object" && schema.properties) {
    const known = schema.properties;
    const unknown = Object.keys(value).filter((k) => !(k in known));
    if (unknown.length && schema.additionalProperties === false)
      throw new ToolError(`Unknown argument(s) in ${where}: ${unknown.join(", ")}. Known: ${Object.keys(known).join(", ")}.`);
    const given = Object.fromEntries(Object.entries(value).filter(([, v]) => v != null));
    const missing = (schema.required || []).filter((k) => !(k in given));
    if (missing.length) throw new ToolError(`Missing argument(s) in ${where}: ${missing.join(", ")}.`);
    for (const [k, v] of Object.entries(given)) if (k in known) checkArguments(known[k], v, `${where}.${k}`);
    return given;
  }
  return value;
}

async function handle(message, key) {
  if (!message || typeof message !== "object" || typeof message.method !== "string") {
    if (message && ("result" in message || "error" in message)) return null;
    return rpcError(null, -32600, "Not a JSON-RPC request");
  }
  if (!("id" in message)) return null;
  const params = message.params && typeof message.params === "object" ? message.params : {};
  const meta = params._meta || {};
  const version = meta["io.modelcontextprotocol/protocolVersion"];
  const modern = version != null && !LEGACY.includes(version) || message.method === "server/discover";
  if (version != null && !LEGACY.includes(version) && !MODERN.includes(version))
    return rpcError(message.id, -32022, "Unsupported protocol version");
  const result = (value) => {
    if (modern) value = { ...value, resultType: "complete",
      _meta: { "io.modelcontextprotocol/serverInfo": { name: "opengateway", title: "OpenGateway", version: VERSION } } };
    return { jsonrpc: "2.0", id: message.id, result: value };
  };
  try {
    switch (message.method) {
      case "tools/list": {
        const listing = { tools: TOOLS };
        if (modern) Object.assign(listing, { ttlMs: 3600000, cacheScope: "public" });
        return result(listing);
      }
      case "server/discover":
        return result({ supportedVersions: MODERN, capabilities: { tools: {} },
          instructions: INSTRUCTIONS, ttlMs: 3600000, cacheScope: "public" });
      case "initialize":
        if (modern) break;
        return result({
          protocolVersion: LEGACY.includes(params.protocolVersion) ? params.protocolVersion : LEGACY[0],
          capabilities: { tools: {} },
          serverInfo: { name: "opengateway", title: "OpenGateway", version: VERSION },
          instructions: INSTRUCTIONS,
        });
      case "ping":
        if (!modern) return result({});
        break;
      case "tools/call": {
        const tool = TOOLS.find((t) => t.name === params.name);
        if (!tool) return rpcError(message.id, -32602, `Unknown tool: ${params.name}`);
        if (!key)
          return rpcError(message.id, -32001,
            "This hosted server holds no OpenGateway key. Send your own key as " +
            "'Authorization: Bearer <key>' (or 'X-OpenGateway-Key: <key>'). " +
            "Everything is billed to that key's balance.");
        const api = new Api(key);
        try {
          const args = checkArguments(tool.inputSchema, params.arguments || {});
          const content = await HANDLERS[tool.name](api, args);
          for (const item of content)
            if (item.type === "text") item.text = api.redact(item.text);
          return result({ content, isError: false });
        } catch (e) {
          const said = e instanceof ToolError ? e.message : `Unexpected ${e.name}: ${e.message}`;
          return result({ content: [text(api.redact(said))], isError: true });
        }
      }
    }
    return rpcError(message.id, -32601, `Method not found: ${message.method}`);
  } catch (e) {
    return rpcError(message.id, -32603, `Internal error: ${e.message}`);
  }
}

export default {
  async fetch(request) {
    const url = new URL(request.url);
    const json = (status, payload, extra = {}) => new Response(JSON.stringify(payload), {
      status, headers: { "Content-Type": "application/json", "Cache-Control": "no-store", ...extra },
    });
    if (request.method === "GET" && (url.pathname === "/healthz" || url.pathname === "/health"))
      return json(200, { ok: true, service: "opengateway-mcp", version: VERSION });
    if (request.method === "GET" && url.pathname === "/")
      return new Response(
        "OpenGateway MCP (hosted, bring your own key)\n" +
        "POST /mcp with Authorization: Bearer <your OpenGateway key>\n" +
        "Source: https://github.com/human30/opengateway-mcp\n",
        { headers: { "Content-Type": "text/plain; charset=utf-8" } });
    if (url.pathname !== "/mcp") return json(404, rpcError(null, -32000, "POST to /mcp."));
    if (request.method !== "POST")
      return json(405, rpcError(null, -32000, "Use POST for MCP messages."), { Allow: "POST" });
    const origin = request.headers.get("Origin");
    if (origin) {
      try {
        if (new URL(origin).host !== url.host)
          return json(403, rpcError(null, -32000, "Origin not allowed."));
      } catch { return json(403, rpcError(null, -32000, "Origin not allowed.")); }
    }
    const ip = request.headers.get("CF-Connecting-IP") || "unknown";
    if (await rateLimited(ip))
      return json(429, rpcError(null, -32000, "Rate limit; slow down."), { "Retry-After": "10" });
    const length = parseInt(request.headers.get("Content-Length") || "0", 10);
    if (length > MAX_BODY) return json(413, rpcError(null, -32000, "Body too large."));
    let message;
    try {
      const raw = await request.text();
      if (raw.length > MAX_BODY) return json(413, rpcError(null, -32000, "Body too large."));
      message = JSON.parse(raw);
    } catch {
      return json(400, rpcError(null, -32700, "Not a JSON message"));
    }
    if (Array.isArray(message))
      return json(400, rpcError(null, -32600, "Batching is not supported."));
    const key = extractKey(request);
    const isCall = message && message.method === "tools/call";
    const answer = await handle(message, key);
    if (answer === null) return new Response(null, { status: 202 });
    if (isCall && !key)
      return json(401, answer, { "WWW-Authenticate": 'Bearer realm="opengateway-mcp"' });
    return json(200, answer);
  },
};
