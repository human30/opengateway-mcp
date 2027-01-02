// OpenGateway MCP on Cloudflare Workers: Streamable HTTP, bring-your-own-key.
// This Worker holds NO OpenGateway key. Every tools/call must carry the
// caller's own key (Authorization: Bearer, or X-OpenGateway-Key); keyless
// tool calls are rejected and nothing is billed to the host. Keys are used
// only for that request's upstream call to apis.opengateway.ai, never logged
// or stored. Tool definitions come from tools.js, which build_tools.py writes
// from the Python server's schemas (scripts/opengateway_mcp/schemas.py).
import { aboutAnswer, ask, askAll, chatPrice, compared, lineUp, standIns } from "./chat.js";
import {
  DEFAULTS, HttpFailure, MAYBE_BILLED, ToolError, UNIT_PRICES, closeNames, costOf, estimate, priceText, text,
  unanswered,
} from "./common.js";
import TOOLS from "./tools.js";

const BASE = "https://apis.opengateway.ai/v1";
const VERSION = "0.3.0";
const LEGACY = ["2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"];
const MODERN = ["2026-07-28"];
const MAX_BODY = 48 * 1024 * 1024;
const MAX_IMAGE = 20 * 1024 * 1024;
const MAX_IMAGES_TOTAL = 32 * 1024 * 1024;
const MAX_AUDIO = 64 * 1024 * 1024;
const MAX_VIDEO_INLINE = 32 * 1024 * 1024;
const RATE_PER_MINUTE = 60;
const PAID_TIMEOUT_MS = 300000;
const ATTEMPTS = 3;
const JOIN_TIMEOUT_MS = PAID_TIMEOUT_MS;
const RESERVED_MS = 3 * PAID_TIMEOUT_MS;
const INSTRUCTIONS =
  "OpenGateway tools over hosted MCP: chat with many models, text to speech, transcription, " +
  "images, video, judgments, embeddings, balance and prices. This server holds no key; " +
  "everything runs on the balance of the key sent with the request.\n" +
  "- Tools marked BILLED spend money from that key's balance. Tell the user the price before a video or a large batch.\n" +
  "- After an error or a timeout, read the message before trying again: a request may already have been billed.\n" +
  "- Media goes in as base64 data URLs and results come back inline; there are no file paths.\n" +
  "- Video takes minutes: opengateway_start_video returns a job_id, opengateway_video_status fetches the result. Never start the same video twice.\n" +
  "- opengateway_chat can search the web (web_search). If a model is blocked another one answers; when the result holds instead_of, tell the user which.\n" +
  "- opengateway_chat asks several models at once with models, to compare them. This server keeps no conversations: to go on with one, put what was said before into the prompt.\n" +
  "- Any paid tool with estimate_only returns the price and sends nothing.\n" +
  "- There is no live voice or realtime model on OpenGateway.";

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
  const digest = await crypto.subtle.digest("SHA-256", typeof s === "string" ? new TextEncoder().encode(s) : s);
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
  // `keep` lets a paid request end and be remembered after its client has gone.
  constructor(key, keep = () => {}) { this.key = key; this.keep = keep; }
  redact(s) { return this.key ? String(s).split(this.key).join("[API key]") : String(s); }
  fetch(path, init, timeoutMs) {
    return fetch(BASE + path, {
      ...init,
      headers: { Accept: "*/*", Authorization: `Bearer ${this.key}`, ...(init.headers || {}) },
      signal: AbortSignal.timeout(timeoutMs),
    });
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
      model_not_found: "Copy an exact ID from opengateway_models.",
      insufficient_balance: "The balance is used up; opengateway_credits shows it.",
    };
    const status = reply.status, said = this.redact(message).slice(0, 400);
    const rejected = [400, 401, 402, 403, 404, 405, 413, 415, 422].includes(status);
    const maybeBilled = paid && !rejected && !turnedAway(status, code);
    let full = `OpenGateway answered HTTP ${status}${code ? ` (${code})` : ""}: ${said}`;
    if (hints[code]) full += ` ${hints[code]}`;
    if (maybeBilled) full += ` ${MAYBE_BILLED}`;
    return new HttpFailure(full, { status, code, maybeBilled, said });
  }
  // A free, read-only request.
  async get(path, timeoutMs = 30000) {
    try { return await this.fetch(path, {}, timeoutMs); }
    catch (e) { throw new ToolError(`OpenGateway could not be reached (${e.name}). Try again later.`); }
  }
  async getJson(path) {
    const reply = await this.get(path);
    if (!reply.ok) throw await this.failure(reply, false);
    return reply.json();
  }
  // Send a billable request, as JSON or as a form, and return its 2xx answer. It goes out again
  // only after an answer that says it was turned away before it started.
  async post(path, body) {
    const form = body instanceof FormData;
    const init = { method: "POST", body: form ? body : JSON.stringify(body) };
    if (!form) init.headers = { "Content-Type": "application/json" };
    for (let attempt = 1; ; attempt++) {
      let reply;
      try { reply = await this.fetch(path, init, PAID_TIMEOUT_MS); }
      catch (e) { throw unanswered(e.name); }
      if (reply.ok) return reply;
      const failure = await this.failure(reply);
      if (attempt === ATTEMPTS || !turnedAway(failure.status, failure.code)) {
        if (failure.code === "model_not_found") {
          const known = await this.models().catch(() => []);
          const names = closeNames(String(form ? body.get("model") : body.model), known.map((m) => m.id));
          if (names.length) failure.message += ` Close to it: ${names.join(", ")}.`;
        }
        throw failure;
      }
      const wait = Math.min(10, Math.max(attempt, parseFloat(reply.headers.get("Retry-After")) || 0));
      await new Promise((r) => setTimeout(r, wait * 1000));
    }
  }
  async postJson(path, body) {
    const reply = await this.post(path, body);
    let payload;
    try { payload = await reply.json(); } catch (e) { throw unanswered(e.name); }
    if (!payload || typeof payload !== "object" || payload.error) throw unanswered("the answer had an unexpected form");
    return payload;
  }
  // The catalog entry, or just the ID when the catalog can't be read or doesn't list it.
  async entry(model) {
    const found = (await this.models().catch(() => [])).find((m) => m.id === model);
    return found ? { ...found, listed: true } : { id: model };
  }
  async models(publicCatalog = false) {
    const cache = caches.default;
    const cacheKey = new Request(
      `https://og-mcp.internal/models/${publicCatalog ? "public" : await sha256(this.key)}`);
    const hit = await cache.match(cacheKey).catch(() => null);
    if (hit) return hit.json();
    const reply = publicCatalog
      ? await fetch(BASE + "/models", { signal: AbortSignal.timeout(30000) })
      : await this.get("/models");
    if (!reply.ok) throw await this.failure(reply, false);
    const payload = await reply.json();
    const items = (payload.data || []).filter((m) => m && m.id);
    await cache.put(cacheKey, new Response(JSON.stringify(items), {
      headers: { "Cache-Control": "max-age=300", "Content-Type": "application/json" },
    })).catch(() => {});
    return items;
  }
}

// The answers that OpenGateway documents as "rejected before it started".
const turnedAway = (status, code) => (status === 529 && code === "overloaded") ||
  (status === 429 && code === "concurrency_limit_exceeded") || (status === 503 && code === "budget_unavailable");

// JSON that doesn't depend on the order in which an object's keys were written. Arrays keep theirs.
function canonical(value) {
  if (Array.isArray(value)) return `[${value.map((item) => canonical(item ?? null)).join(",")}]`;
  if (!value || typeof value !== "object") return JSON.stringify(value);
  const names = Object.keys(value).filter((name) => value[name] !== undefined).sort();
  return `{${names.map((name) => `${JSON.stringify(name)}:${canonical(value[name])}`).join(",")}}`;
}

// The paid requests running in this isolate, by their fingerprint.
const running = new Map();

// Duplicate-payment guard: the same key and the same paid request join the one that is running,
// or get its result for an hour, instead of being billed again. `wanted` is what the request
// comes to with all defaults filled in, so that it doesn't matter how the caller put it.
// Best effort: isolates don't see each other's running requests and the cache is per colo, so
// two requests at the same moment in different isolates are both billed.
async function dedupe(api, tool, wanted, work) {
  const digest = await sha256(api.key + "\n" + tool + "\n" + canonical(wanted));
  // Nothing may be awaited between this look-up and the reservation below.
  const first = running.get(digest);
  if (first && Date.now() - first.since < RESERVED_MS) return reused(await joined(first.outcome));
  const cacheKey = new Request(`https://og-mcp.internal/paid/${digest}`);
  const cache = caches.default;
  const entry = { since: Date.now() };
  entry.outcome = (async () => {
    try {
      const hit = await cache.match(cacheKey).catch(() => null);
      if (hit) return { content: await hit.json(), old: true };
      const content = await work();
      await cache.put(cacheKey, new Response(JSON.stringify(content), {
        headers: { "Cache-Control": "max-age=3600", "Content-Type": "application/json" },
      })).catch(() => {});
      return { content };
    } finally {
      if (running.get(digest) === entry) running.delete(digest);
    }
  })();
  running.set(digest, entry);
  api.keep(entry.outcome.catch(() => {}));
  const { content, old } = await entry.outcome;
  return old ? reused(content) : content;
}

const reused = (content) =>
  [...content, text("This is the answer to the same request made a moment ago; it was not billed again.")];

// The content of a request that somebody else started. If Cloudflare ends that one early, its
// promise never settles, so nobody waits for it without a limit.
async function joined(outcome) {
  let timer;
  const limit = new Promise((_, reject) => {
    timer = setTimeout(() => reject(new ToolError("The same request is already running and has no " +
      `answer yet. ${MAYBE_BILLED}`)), JOIN_TIMEOUT_MS);
  });
  try { return (await Promise.race([outcome, limit])).content; } finally { clearTimeout(timer); }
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
    const several = compared(args), images = dataUrls(args.images), lines = [];
    for (const model of several.length ? several : [args.model || DEFAULTS.chat])
      lines.push(await lineUp(api, model, several.length ? { ...args, fallbacks: [] } : args));
    if (args.estimate_only)
      return [text(await chatPrice(api, args, lines, prompt, images, several.length > 0))];
    // Who was asked for and not who is left in `lines`, which changes with the catalog.
    const wanted = {
      models: several.length ? several : [lines[0].line[0]], prompt, images,
      fallbacks: several.length ? [] : standIns(lines[0].line[0], args),
      system: args.system || undefined, web_search: args.web_search === true, json: args.json === true,
      temperature: args.temperature, max_output_tokens: args.max_output_tokens,
      reasoning_effort: args.reasoning_effort,
    };
    return dedupe(api, "chat", wanted, async () => {
      const one = async (line) => {
        const facts = await ask(api, args, prompt, images, line);
        return { words: api.redact(facts.text), details: await aboutAnswer(api, facts, args) };
      };
      const { words, details } = several.length
        ? await askAll(one, lines, args.web_search === true) : await one(lines[0]);
      let answer = words;
      if (answer.length > 1000000) {
        const note = `${answer.length} characters; truncated at 1000000 here.`;
        details.note = [details.note, note].filter(Boolean).join(" ");
        answer = answer.slice(0, 1000000);
      }
      return [text(answer || "(The model returned no text.)"), text(details)];
    });
  },

  async opengateway_text_to_speech(api, args) {
    const words = requiredText(args, "text");
    const units = [...words].length;
    if (args.estimate_only) return [text(estimate(await api.entry(args.model || DEFAULTS.tts), { units }))];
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
    return dedupe(api, "speech", body, async () => {
      const reply = await api.post("/audio/speech", body);
      let raw;
      try { raw = new Uint8Array(await reply.arrayBuffer()); } catch (e) { throw unanswered(e.name); }
      const mime = sniff(raw);
      if (!mime.startsWith("audio/")) throw unanswered("no audio came back");
      return [
        { type: "audio", data: b64encode(raw), mimeType: mime },
        text({ model: body.model, voice: body.voice, characters: units,
          ...(UNIT_PRICES[body.model] ? costOf({ id: body.model }, { units }) : {}) }),
      ];
    });
  },

  async opengateway_transcribe(api, args) {
    const { raw, mime, name } = loadMedia(args.audio, ["audio/", "video/"], MAX_AUDIO);
    if (args.estimate_only) return [text(estimate(await api.entry(args.model || DEFAULTS.stt)))];
    const fields = { model: args.model || DEFAULTS.stt };
    for (const name of ["language", "prompt"]) if (args[name]) fields[name] = args[name];
    return dedupe(api, "transcribe", { ...fields, audio: await sha256(raw) }, async () => {
      const form = new FormData();
      for (const [name, value] of Object.entries(fields)) form.set(name, value);
      form.set("file", new Blob([raw], { type: mime }), name);
      const payload = await api.postJson("/audio/transcriptions", form);
      if (typeof payload.text !== "string") throw unanswered("it had no transcript");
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
    const entry = await api.entry(model);
    if (args.estimate_only) return [text(estimate(entry, { units: seconds, size: resolution }))];
    const work = async () => {
      let body = { model, prompt, seconds, size };
      if (image) {
        const form = new FormData();
        form.set("model", model); form.set("prompt", prompt);
        form.set("seconds", String(seconds)); form.set("size", size);
        form.set("input_reference", new Blob([image.raw], { type: image.mime }), image.name);
        body = form;
      }
      const payload = await api.postJson("/videos", body);
      if (!payload.id) throw unanswered("it had no usable job ID");
      return [text({
        job_id: payload.id, status: payload.status || "queued", model, seconds, resolution,
        ...costOf(entry, { units: seconds, size: resolution }),
        next: "Rendering takes minutes. Call opengateway_video_status with this job_id; never start the same video again.",
      })];
    };
    if (args.new_take) return work();
    const wanted = { model, prompt, seconds, size, image: image ? await sha256(image.raw) : undefined };
    return dedupe(api, "video", wanted, work);
  },

  async opengateway_video_status(api, args) {
    const jobId = String(args.job_id || "").trim();
    if (!jobId) throw new ToolError("Give the job_id from opengateway_start_video (the hosted server keeps no order list).");
    if (!/^[A-Za-z0-9_-][A-Za-z0-9_.:-]{0,255}$/.test(jobId)) throw new ToolError("Invalid video job ID.");
    const deadline = Date.now() + Math.min(args.wait_seconds ?? 45, 120) * 1000;
    let job = null, status = "unknown";
    while (true) {
      const reply = await api.get(`/videos/${encodeURIComponent(jobId)}`);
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
    const reply = await api.get(`/videos/${encodeURIComponent(jobId)}/content`, 120000);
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
    // Objects and arrays go in as such, so that questions can point at fields.
    try { state = /^\s*[{[]/.test(content) ? JSON.parse(content) : content; } catch { state = content; }
    const images = dataUrls(args.images);
    const frames = dataUrls(args.video_frames);
    const questions = typedQuestions(args.questions);
    const model = args.model || (images.length || frames.length ? DEFAULTS.decideImage : DEFAULTS.decideText);
    if (args.estimate_only)
      return [text(estimate(await api.entry(model), { words: content + JSON.stringify(questions) }))];
    const body = { model, state, questions };
    if (images.length) body.images = images;
    if (frames.length) body.videos = [{ frames, fps: args.fps || 1.0 }];
    // As text, because the order of the questions and options may matter to the model.
    return dedupe(api, "decide", { ...body, questions: JSON.stringify(questions) }, async () => {
      const payload = await api.postJson("/decisions", body);
      if (!Object.keys(questions).every((name) => payload.answers && name in payload.answers))
        throw unanswered("it had no answers");
      const answers = Object.fromEntries(Object.entries(payload.answers).map(([name, value]) => [name,
        value?.type === "noul" ? { type: "yes_no", probability_of_yes: value.noul } : value]));
      return [text({ answers, model: payload.model || body.model, usage: payload.usage || {} })];
    });
  },

  async opengateway_embed(api, args) {
    const { texts, query, documents } = args;
    if (texts && (query || documents)) throw new ToolError("Give either texts, or query with documents, not both.");
    if (!texts && !(query && documents)) throw new ToolError("Give texts to embed, or query with documents to rank them.");
    const model = args.model || DEFAULTS.embed;
    if (args.estimate_only)
      return [text(estimate(await api.entry(model), { words: (texts || [query, ...documents]).join("\n") }))];
    const kind = args.input_type || "document", size = args.dimensions;
    const wanted = texts ? { model, size, texts, kind } : { model, size, query, documents };
    return dedupe(api, "embed", wanted, async () => {
      const vectors = async (input, kind) => {
        const out = [];
        for (let i = 0; i < input.length; i += 128) {
          const body = { model, input: input.slice(i, i + 128), input_type: kind };
          if (size) body.dimensions = size;
          const payload = await api.postJson("/embeddings", body);
          const items = [...(payload.data || [])].sort((a, b) => a.index - b.index);
          if (items.length !== body.input.length)
            throw unanswered("the vectors had an unexpected form");
          out.push(...items.map((item) => item.embedding));
        }
        return out;
      };
      if (texts) {
        const found = await vectors(texts, kind);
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
      const reply = await api.get(`/generation?id=${encodeURIComponent(id)}`);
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

// The questions as OpenGateway's Decisions API wants them, by their id.
function typedQuestions(asked) {
  const questions = Object.create(null);
  for (const item of asked) {
    const name = item.id.trim();
    if (!name || name in questions) throw new ToolError("Every question needs its own non-empty id.");
    const question = { instructions: item.question };
    if (item.type === "yes_no") {
      question.type = "noul";
      if (item.yes_means || item.no_means)
        question.criteria = { true: item.yes_means ?? null, false: item.no_means ?? null };
    } else if (item.type === "choice") {
      question.type = "choice";
      question.criteria = Object.fromEntries((item.options || []).map((o) => [o.name, o.description ?? null]));
      if (Object.keys(question.criteria).length < 2)
        throw new ToolError(`Question ${name} is a choice, so it needs two or more options.`);
    } else {
      question.type = "score";
      question.criteria = item.levels || [];
      if (question.criteria.length < 2 || question.criteria.length > 10)
        throw new ToolError(`Question ${name} is a score, so it needs two to ten levels.`);
    }
    questions[name] = question;
  }
  return questions;
}

async function imageTool(api, args, sources) {
  const prompt = requiredText(args, "prompt");
  const sizes = { landscape: "1536x1024", square: "1024x1024", portrait: "1024x1536" };
  const size = sizes[args.size] || args.size || "1536x1024";
  if (size !== "auto" && !/^\d{2,5}x\d{2,5}$/.test(size))
    throw new ToolError("size must be landscape, square, portrait, auto or WIDTHxHEIGHT.");
  const fields = { model: args.model || DEFAULTS.image, prompt, size };
  if (args.format) fields.output_format = args.format;
  for (const k of ["quality", "background", "n"]) if (args[k]) fields[k] = args[k];
  if (args.estimate_only)
    return [text(estimate(await api.entry(fields.model), { units: args.n || 1, words: prompt }))];
  const src = await Promise.all(sources.map((s) => sha256(s.raw)));
  return dedupe(api, "image", { ...fields, n: args.n || 1, src }, async () => {
    let payload;
    if (sources.length) {
      const form = new FormData();
      for (const [k, v] of Object.entries(fields)) form.set(k, String(v));
      for (const s of sources) form.append("image", new Blob([s.raw], { type: s.mime }), s.name);
      payload = await api.postJson("/images/edits", form);
    } else {
      payload = await api.postJson("/images/generations", fields);
    }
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
      throw unanswered(problems.join("; ") || "no picture came back");
    const details = { model: fields.model, size: String(payload.size || size) };
    if (problems.length) details.warning = `Some items could not be fetched: ${problems.join("; ")}. Already billed; do not reorder.`;
    if (payload.usage) details.usage = payload.usage;
    if (UNIT_PRICES[fields.model] || payload.usage?.cost != null)
      Object.assign(details, costOf({ id: fields.model }, { units: items.length, usage: payload.usage }));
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

async function handle(message, key, keep) {
  if (!message || typeof message !== "object" || typeof message.method !== "string") {
    if (message && typeof message === "object" && ("result" in message || "error" in message)) return null;
    return rpcError(null, -32600, "Not a JSON-RPC request");
  }
  if (!("id" in message)) return null;
  const params = message.params ?? {};
  // MCP takes only objects. An empty array is what some clients make of an empty object.
  if (typeof params !== "object" || (Array.isArray(params) && params.length))
    return rpcError(message.id, -32602, "params must be an object");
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
        const api = new Api(key, keep);
        try {
          if (tool.name === "opengateway_chat" && params.arguments?.conversation)
            throw new ToolError("The hosted server keeps no conversations. Nothing was sent. Put what " +
              "was said before into the prompt.");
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

// --- OAuth 2.1 (stateless, sealed tokens) -----------------------------------
// For clients that only accept OAuth (Gemini/ChatGPT/Claude web connectors).
// The user pastes their own OpenGateway key once on /authorize; the key is
// AES-GCM-sealed into the issued tokens and never stored server-side. The
// only Worker secret is OAUTH_SEALING_KEY (base64, 32 bytes), used to seal
// and unseal; it is not an OpenGateway key and cannot spend anything.
const TOKEN_PREFIX = "ogmcp1.";
const b64url = (raw) => btoa(String.fromCharCode(...raw)).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
const unb64url = (s) => Uint8Array.from(atob(s.replace(/-/g, "+").replace(/_/g, "/")), (c) => c.charCodeAt(0));

async function sealingKey(env) {
  const raw = env && env.OAUTH_SEALING_KEY;
  if (!raw) return null;
  try {
    const bytes = unb64url(String(raw).trim());
    if (bytes.length !== 32) return null;
    return await crypto.subtle.importKey("raw", bytes, "AES-GCM", false, ["encrypt", "decrypt"]);
  } catch { return null; }
}

async function seal(env, payload) {
  const key = await sealingKey(env);
  if (!key) throw new Error("oauth_unconfigured");
  const iv = crypto.getRandomValues(new Uint8Array(12));
  const data = new TextEncoder().encode(JSON.stringify(payload));
  const cipher = new Uint8Array(await crypto.subtle.encrypt({ name: "AES-GCM", iv }, key, data));
  return TOKEN_PREFIX + b64url(iv) + "." + b64url(cipher);
}

async function unseal(env, token) {
  if (!token || !String(token).startsWith(TOKEN_PREFIX)) return null;
  const key = await sealingKey(env);
  if (!key) return null;
  try {
    const [ivPart, cipherPart] = String(token).slice(TOKEN_PREFIX.length).split(".");
    const plain = await crypto.subtle.decrypt(
      { name: "AES-GCM", iv: unb64url(ivPart) }, key, unb64url(cipherPart));
    const payload = JSON.parse(new TextDecoder().decode(plain));
    if (payload.exp && payload.exp < Math.floor(Date.now() / 1000)) return null;
    return payload;
  } catch { return null; }
}

const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) =>
  ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

function validRedirect(uri) {
  try {
    const u = new URL(uri);
    if (u.hash) return false;
    if (u.protocol === "https:") return true;
    return u.protocol === "http:" && ["localhost", "127.0.0.1", "[::1]"].includes(u.hostname);
  } catch { return false; }
}

async function clientRedirects(env, clientId) {
  // Dynamic registration: client_id is itself a sealed registration record.
  const sealed = await unseal(env, clientId);
  if (sealed && sealed.typ === "client" && Array.isArray(sealed.redirect_uris))
    return { redirect_uris: sealed.redirect_uris, client_name: sealed.client_name || "" };
  // Client ID Metadata Document: client_id is an https URL to a JSON doc.
  if (/^https:\/\//.test(clientId || "")) {
    try {
      const u = new URL(clientId);
      if (!u.pathname || u.pathname === "/") return null;
      if (/^(localhost|127\.|10\.|192\.168\.|172\.(1[6-9]|2\d|3[01])\.|\[)/.test(u.hostname)) return null;
      const reply = await fetch(u, { signal: AbortSignal.timeout(5000), redirect: "error",
        headers: { Accept: "application/json" } });
      if (!reply.ok) return null;
      const raw = await reply.text();
      if (raw.length > 65536) return null;
      const doc = JSON.parse(raw);
      if (doc.client_id !== clientId || !Array.isArray(doc.redirect_uris)) return null;
      return { redirect_uris: doc.redirect_uris.filter(validRedirect), client_name: doc.client_name || "" };
    } catch { return null; }
  }
  return null;
}

function oauthError(status, error, description) {
  return new Response(JSON.stringify({ error, error_description: description }), {
    status, headers: { "Content-Type": "application/json", "Cache-Control": "no-store" },
  });
}

async function handleOAuth(request, env, url) {
  const origin = url.origin;
  const resource = origin + "/mcp";
  const json = (status, payload) => new Response(JSON.stringify(payload), {
    status, headers: { "Content-Type": "application/json", "Cache-Control": "no-store" },
  });

  if (url.pathname === "/.well-known/oauth-protected-resource" ||
      url.pathname === "/.well-known/oauth-protected-resource/mcp") {
    if (request.method !== "GET") return oauthError(405, "invalid_request", "Use GET.");
    return json(200, {
      resource, authorization_servers: [origin], scopes_supported: ["mcp"],
      bearer_methods_supported: ["header"], resource_name: "OpenGateway MCP",
    });
  }
  if (url.pathname === "/.well-known/oauth-authorization-server" ||
      url.pathname === "/.well-known/openid-configuration") {
    if (request.method !== "GET") return oauthError(405, "invalid_request", "Use GET.");
    return json(200, {
      issuer: origin,
      authorization_endpoint: origin + "/authorize",
      token_endpoint: origin + "/token",
      registration_endpoint: origin + "/register",
      scopes_supported: ["mcp"],
      response_types_supported: ["code"],
      grant_types_supported: ["authorization_code", "refresh_token"],
      code_challenge_methods_supported: ["S256"],
      token_endpoint_auth_methods_supported: ["none"],
      client_id_metadata_document_supported: true,
      authorization_response_iss_parameter_supported: true,
    });
  }
  if (!(await sealingKey(env)))
    return oauthError(503, "temporarily_unavailable", "OAuth is not configured on this server.");

  if (url.pathname === "/register") {
    if (request.method !== "POST") return oauthError(405, "invalid_request", "Use POST.");
    let body;
    try { body = await request.json(); } catch { return oauthError(400, "invalid_client_metadata", "JSON body required."); }
    const redirects = Array.isArray(body.redirect_uris) ? body.redirect_uris.filter(validRedirect) : [];
    if (!redirects.length || redirects.length !== (body.redirect_uris || []).length)
      return oauthError(400, "invalid_redirect_uri", "redirect_uris must be https (or http localhost) without fragments.");
    const clientId = await seal(env, { typ: "client", redirect_uris: redirects,
      client_name: String(body.client_name || "").slice(0, 200), iat: Math.floor(Date.now() / 1000) });
    return json(201, {
      client_id: clientId, client_id_issued_at: Math.floor(Date.now() / 1000),
      redirect_uris: redirects, client_name: body.client_name || undefined,
      grant_types: ["authorization_code", "refresh_token"], response_types: ["code"],
      token_endpoint_auth_method: "none", scope: "mcp",
    });
  }

  if (url.pathname === "/authorize") {
    const params = request.method === "GET"
      ? url.searchParams
      : new URLSearchParams(await request.text());
    const get = (n) => params.get(n) || "";
    const clientId = get("client_id"), redirectUri = get("redirect_uri");
    const client = await clientRedirects(env, clientId);
    if (!client) return oauthError(400, "invalid_client", "Unknown client_id; register first.");
    if (!client.redirect_uris.includes(redirectUri))
      return oauthError(400, "invalid_redirect_uri", "redirect_uri does not match the registered one.");
    const fail = (error, description) => {
      const back = new URL(redirectUri);
      back.searchParams.set("error", error);
      back.searchParams.set("error_description", description);
      if (get("state")) back.searchParams.set("state", get("state"));
      back.searchParams.set("iss", origin);
      return Response.redirect(back.toString(), 302);
    };
    if (get("response_type") !== "code") return fail("unsupported_response_type", "Only code is supported.");
    if (!get("code_challenge") || get("code_challenge_method") !== "S256")
      return fail("invalid_request", "PKCE with S256 is required.");
    const wantedResource = get("resource");
    if (wantedResource && wantedResource !== resource)
      return fail("invalid_target", "resource must be " + resource);
    if (get("scope") && !get("scope").split(" ").every((s) => s === "mcp"))
      return fail("invalid_scope", "Only the mcp scope is supported.");

    if (request.method === "GET") {
      const csrf = await seal(env, { typ: "csrf", exp: Math.floor(Date.now() / 1000) + 600,
        bind: await sha256(clientId + "\n" + redirectUri + "\n" + get("code_challenge")) });
      const hidden = ["response_type", "client_id", "redirect_uri", "state", "scope",
        "code_challenge", "code_challenge_method", "resource"]
        .map((n) => `<input type="hidden" name="${n}" value="${esc(get(n))}">`).join("");
      const html = `<!doctype html><html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>OpenGateway MCP 연결 / Connect</title>
<style>body{font-family:system-ui,sans-serif;max-width:34rem;margin:3rem auto;padding:0 1rem;line-height:1.6}
input[type=password]{width:100%;padding:.7rem;font-size:1rem;box-sizing:border-box}
button{margin-top:1rem;padding:.7rem 1.4rem;font-size:1rem;cursor:pointer}
.note{background:#f4f4f5;border-radius:.5rem;padding:1rem}</style></head><body>
<h1>OpenGateway MCP 연결</h1>
<p>${esc(client.client_name || "클라이언트")}가 OpenGateway MCP에 연결하려고 해요.
본인의 OpenGateway API 키를 한 번만 넣어주세요.</p>
<div class="note"><p><strong>키는 서버에 저장되지 않아요.</strong> 암호화해서 발급되는 토큰 안에만
봉인되고, 도구 호출 때 그 키로만 과금돼요. 연결을 끊으려면 OpenGateway에서 키를 폐기하세요.</p>
<p><strong>Your key is not stored on the server.</strong> It is encrypted into the issued
token only, and every call is billed to that key. Revoke the key at OpenGateway to disconnect.</p></div>
<form method="post" action="/authorize">${hidden}
<input type="hidden" name="csrf" value="${esc(csrf)}">
<label>OpenGateway API 키 / API key<br>
<input type="password" name="api_key" required autocomplete="off" autofocus></label><br>
<button type="submit">연결 / Connect</button></form>
<p><a href="https://opengateway.ai">OpenGateway</a>에서 키를 만들 수 있어요.</p>
</body></html>`;
      return new Response(html, { headers: {
        "Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store",
        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self' https: http://localhost:* http://127.0.0.1:*",
        "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer",
      }});
    }
    if (request.method !== "POST") return oauthError(405, "invalid_request", "Use GET or POST.");
    // No Origin check here: /authorize is a browser-facing OAuth endpoint.
    // Clients such as Gemini web may embed it (opaque "null" Origin) or
    // otherwise send a non-self Origin on the form POST, and rejecting
    // those breaks the flow. CSRF is bounded by the sealed form token
    // below plus PKCE + state + exact redirect_uri matching: a forged
    // POST can only mint a code for the attacker's own key/challenge,
    // which the real client will not exchange. /mcp keeps its Origin
    // check (DNS-rebinding protection for the MCP endpoint itself).
    const csrf = await unseal(env, get("csrf"));
    if (!csrf || csrf.typ !== "csrf" ||
        csrf.bind !== await sha256(clientId + "\n" + redirectUri + "\n" + get("code_challenge")))
      return oauthError(400, "invalid_request", "Form expired; start again.");
    const apiKey = get("api_key").trim();
    if (apiKey.length < 8 || apiKey.length > 512 || ![...apiKey].every((c) => c >= "!" && c <= "~"))
      return oauthError(400, "invalid_request", "That does not look like an API key.");
    const code = await seal(env, { typ: "code", key: apiKey, client_id: clientId,
      redirect_uri: redirectUri, code_challenge: get("code_challenge"), resource,
      exp: Math.floor(Date.now() / 1000) + 300 });
    const back = new URL(redirectUri);
    back.searchParams.set("code", code);
    if (get("state")) back.searchParams.set("state", get("state"));
    back.searchParams.set("iss", origin);
    return Response.redirect(back.toString(), 302);
  }

  if (url.pathname === "/token") {
    if (request.method !== "POST") return oauthError(405, "invalid_request", "Use POST.");
    const params = new URLSearchParams(await request.text());
    const get = (n) => params.get(n) || "";
    const wantedResource = get("resource");
    if (wantedResource && wantedResource !== resource)
      return oauthError(400, "invalid_target", "resource must be " + resource);
    const issue = async (apiKey, clientId) => {
      const now = Math.floor(Date.now() / 1000);
      return json(200, {
        access_token: await seal(env, { typ: "access", key: apiKey, client_id: clientId,
          resource, exp: now + 3600 }),
        token_type: "Bearer", expires_in: 3600, scope: "mcp",
        refresh_token: await seal(env, { typ: "refresh", key: apiKey, client_id: clientId,
          resource, exp: now + 30 * 86400 }),
      });
    };
    if (get("grant_type") === "authorization_code") {
      const code = await unseal(env, get("code"));
      if (!code || code.typ !== "code")
        return oauthError(400, "invalid_grant", "Code is invalid or expired.");
      if (get("client_id") && get("client_id") !== code.client_id)
        return oauthError(400, "invalid_grant", "client_id does not match the code.");
      if (get("redirect_uri") && get("redirect_uri") !== code.redirect_uri)
        return oauthError(400, "invalid_grant", "redirect_uri does not match the code.");
      const verifier = get("code_verifier");
      if (!verifier) return oauthError(400, "invalid_request", "code_verifier is required.");
      const digest = new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(verifier)));
      if (b64url(digest) !== code.code_challenge)
        return oauthError(400, "invalid_grant", "PKCE verification failed.");
      return issue(code.key, code.client_id);
    }
    if (get("grant_type") === "refresh_token") {
      const refresh = await unseal(env, get("refresh_token"));
      if (!refresh || refresh.typ !== "refresh" || refresh.resource !== resource)
        return oauthError(400, "invalid_grant", "Refresh token is invalid or expired.");
      if (get("client_id") && get("client_id") !== refresh.client_id)
        return oauthError(400, "invalid_grant", "client_id does not match the refresh token.");
      return issue(refresh.key, refresh.client_id);
    }
    return oauthError(400, "unsupported_grant_type", "Use authorization_code or refresh_token.");
  }
  return null;
}

async function resolveKey(request, env, url) {
  const raw = extractKey(request);
  if (!raw) return "";
  if (!raw.startsWith(TOKEN_PREFIX)) return raw;
  const payload = await unseal(env, raw);
  if (!payload || payload.typ !== "access" || payload.resource !== url.origin + "/mcp") return "";
  return payload.key || "";
}

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    const json = (status, payload, extra = {}) => new Response(JSON.stringify(payload), {
      status, headers: { "Content-Type": "application/json", "Cache-Control": "no-store", ...extra },
    });
    if (request.method === "GET" && (url.pathname === "/healthz" || url.pathname === "/health"))
      return json(200, { ok: true, service: "opengateway-mcp", version: VERSION });
    if (request.method === "GET" && url.pathname === "/")
      return new Response(
        "OpenGateway MCP (hosted, bring your own key)\n" +
        "POST /mcp with Authorization: Bearer <your OpenGateway key>, or connect via OAuth\n" +
        "Source: https://github.com/human30/opengateway-mcp\n",
        { headers: { "Content-Type": "text/plain; charset=utf-8" } });
    if (url.pathname !== "/mcp") {
      const oauth = await handleOAuth(request, env, url);
      if (oauth) return oauth;
      return json(404, rpcError(null, -32000, "POST to /mcp."));
    }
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
    const key = await resolveKey(request, env, url);
    const isCall = message && message.method === "tools/call";
    const answer = await handle(message, key, (work) => ctx?.waitUntil?.(work));
    if (answer === null) return new Response(null, { status: 202 });
    if (isCall && !key)
      return json(401, answer, { "WWW-Authenticate":
        `Bearer realm="opengateway-mcp", resource_metadata="${url.origin}/.well-known/oauth-protected-resource/mcp", scope="mcp"` });
    return json(200, answer);
  },
};
