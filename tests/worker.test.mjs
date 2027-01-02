// What only the hosted Worker does: node --test tests/worker.test.mjs
// What it shares with the local server is in test_chat.py. Nothing here leaves this process.
import assert from "node:assert/strict";
import { beforeEach, test } from "node:test";
import worker from "../worker/src/index.js";
import { Reservations } from "../worker/src/once.js";

const ECO = "deepseek/deepseek-v4.1-flash-eco", LUNA = "openai/gpt-6-luna", HAIKU = "anthropic/claude-haiku-5-5";
const KEY = "sk-test-fake-key-123456";
const CATALOG = [ECO, LUNA, HAIKU].map((id) => ({
  id, status: "active", endpoints: ["chat_completions", "responses"],
  pricing: { prompt: "0.000001", completion: "0.000002" },
}));
const PNG = "data:image/png;base64," + Buffer.from("\x89PNG\r\n\x1a\n" + "\0".repeat(8), "latin1").toString("base64");
const json = (payload, status = 200) => new Response(JSON.stringify(payload), {
  status, headers: { "Content-Type": "application/json" },
});

let paid, answers, store, catalog, gate;

// The stand-in for OpenGateway's paid endpoints.
function answer(path, body) {
  if (path === "/chat/completions")
    return json({ id: "c", model: body.model, usage: { cost: 0.0001 },
      choices: [{ message: { content: `from ${body.model}` }, finish_reason: "stop" }] });
  if (path === "/audio/speech") return new Response(Buffer.from("ID3" + "\0".repeat(20)));
  if (path === "/audio/transcriptions") return json({ text: "hello" });
  if (path.startsWith("/images/")) return json({ data: [{ b64_json: PNG }] });
  if (path === "/videos") return json({ id: `video_${paid.length}`, status: "queued" });
  if (path === "/decisions")
    return json({ answers: Object.fromEntries(Object.keys(body.questions).map((name) => [name, { type: "noul", noul: 1 }])) });
  if (path === "/embeddings")
    return json({ data: body.input.map((_, index) => ({ index, embedding: [1, index] })) });
  throw new Error(`Unexpected request: ${path}`);
}

beforeEach(() => {
  [paid, answers, store, catalog, gate] = [[], [], new Map(), CATALOG, null];
  globalThis.caches = { default: {
    match: async (request) => store.get(request.url)?.clone(),
    put: async (request, response) => { store.set(request.url, response.clone()); },
  } };
  globalThis.fetch = async (url, init = {}) => {
    const path = String(url).replace("https://apis.opengateway.ai/v1", "");
    if (path === "/models") return catalog ? json({ data: catalog }) : json({}, 500);
    if (path.startsWith("/videos/")) return json({ status: "in_progress" });
    const body = init.body instanceof FormData ? Object.fromEntries(init.body) : JSON.parse(init.body);
    paid.push({ path, body });
    const next = answers.shift();
    if (gate) await gate;
    return next ? next(path, body) : answer(path, body);
  };
});

let caller = 0;
async function send(message, { key = KEY, ctx } = {}) {
  const reply = await worker.fetch(new Request("https://og-mcp.test/mcp", {
    method: "POST", body: JSON.stringify(message),
    headers: { "Content-Type": "application/json", "CF-Connecting-IP": String(caller++),
      ...(key ? { Authorization: `Bearer ${key}` } : {}) },
  }), {}, ctx);
  const raw = await reply.text();
  return { status: reply.status, headers: reply.headers, body: raw ? JSON.parse(raw) : null };
}
async function call(name, args, options) {
  const { body } = await send({ jsonrpc: "2.0", id: 1, method: "tools/call",
    params: { name: `opengateway_${name}`, arguments: args } }, options);
  return body.result;
}
const isReused = (result) => result.content.some((item) => item.text?.includes("not billed again"));
const details = (result) => JSON.parse(result.content[1].text);
const until = async (ready) => { while (!ready()) await new Promise((r) => setTimeout(r, 1)); };

// A clock that stands still until `tick`. `waits` holds the length of every timer that was set.
function stopClock(t) {
  t.mock.timers.enable({ apis: ["setTimeout", "Date"], now: Date.now() });
  const set = globalThis.setTimeout, waits = [];
  globalThis.setTimeout = (run, ms, ...rest) => { waits.push(ms); return set(run, ms, ...rest); };
  // Hashing takes real time in another thread, so this waits for what has to happen first.
  const reach = async (ready) => {
    for (const end = performance.now() + 10_000; !ready();) {
      assert.ok(performance.now() < end, `Never happened: ${ready}`);
      await new Promise((resolve) => setImmediate(resolve));
    }
  };
  return { tick: (ms) => t.mock.timers.tick(ms), reach, waits };
}
const JOINED = 300_000; // How long somebody waits for a request that is already running.
const SILENT = 330_000; // How long a silent reservation survives before being dropped.

// --- the same request, put in another way ------------------------------------

const question = { id: "q", type: "choice", question: "Which?", options: [{ name: "a", description: "A" }, { name: "b" }] };
const turned = { options: [{ description: "A", name: "a" }, { name: "b" }], question: "Which?", type: "choice", id: "q" };
const MP3 = "data:audio/mpeg;base64," + Buffer.from("ID3" + "\0".repeat(20)).toString("base64");
const SAME = [
  ["chat: keys in another order", "chat", { prompt: "hi", system: "be kind" }, { system: "be kind", prompt: "hi" }],
  ["chat: defaults spelled out", "chat", { prompt: "hi" },
    { prompt: "hi", model: ECO, fallbacks: [LUNA, HAIKU], web_search: false, json: false, estimate_only: false, system: null }],
  ["chat: two ways to want no stand-in", "chat", { prompt: "hi", fallbacks: [] }, { prompt: "hi", fallbacks: ["none"] }],
  ["speech: defaults spelled out", "text_to_speech", { text: "hi" },
    { speed: 1, format: "mp3", language: "Auto", voice: "ryan", model: "sionic-ai/qwen3-tts-1.7b", text: "hi" }],
  ["transcript: defaults spelled out", "transcribe", { audio: MP3 }, { model: "sionic-ai/qwen3-asr-1.7b", audio: MP3 }],
  ["image: defaults spelled out", "generate_image", { prompt: "a cat" },
    { n: 1, size: "landscape", model: "sionic-ai/flux-3-image-klein", prompt: "a cat" }],
  ["image: a size and its name", "generate_image", { prompt: "a cat", size: "square" }, { size: "1024x1024", prompt: "a cat" }],
  ["video: defaults spelled out", "start_video", { prompt: "waves" },
    { seconds: 6, resolution: "768p", aspect_ratio: "16:9", model: "minimax/MiniMax-H3", new_take: false, prompt: "waves" }],
  ["judgment: keys in another order at every depth", "decide",
    { content: '{"a": {"x": 1, "y": 2}}', questions: [question] },
    { questions: [turned], content: '{"a": {"y": 2, "x": 1}}', model: "sionic-ai/decider-4b" }],
  ["vectors: defaults spelled out", "embed", { texts: ["a", "b"] }, { input_type: "document", texts: ["a", "b"] }],
  ["ranking: keys in another order", "embed", { query: "a", documents: ["b"] }, { documents: ["b"], query: "a" }],
];
for (const [title, tool, first, second] of SAME)
  test(`billed once: ${title}`, async () => {
    assert.equal(isReused(await call(tool, first)), false);
    const count = paid.length;
    assert.ok(count);
    assert.equal(isReused(await call(tool, second)), true);
    assert.equal(paid.length, count);
  });

const OTHER = [
  ["chat", { prompt: "hi" }, { prompt: "hi", temperature: 0 }],
  ["chat", { prompt: "hi" }, { prompt: "hi", images: [PNG] }],
  ["chat", { prompt: "hi" }, { prompt: "hi", fallbacks: [] }],
  ["chat", { prompt: "hi", fallbacks: [LUNA, HAIKU] }, { prompt: "hi", fallbacks: [HAIKU, LUNA] }],
  ["chat", { prompt: "hi", models: [ECO, LUNA] }, { prompt: "hi", models: [LUNA, ECO] }],
  ["text_to_speech", { text: "hi" }, { text: "hi", speed: 2 }],
  ["generate_image", { prompt: "a cat" }, { prompt: "a cat", n: 2 }],
  ["start_video", { prompt: "waves" }, { prompt: "waves", image: PNG }],
  ["decide", { content: "x", questions: [question] },
    { content: "x", questions: [{ ...question, options: [...question.options].reverse() }] }],
  ["decide", { content: '{"a": null}', questions: [question] }, { content: "{}", questions: [question] }],
  ["embed", { texts: ["a", "b"] }, { texts: ["b", "a"] }],
  ["embed", { texts: ["a"] }, { texts: ["a"], input_type: "query" }],
];
for (const [tool, first, second] of OTHER)
  test(`different requests: ${tool} ${JSON.stringify(second).slice(0, 70)}`, async () => {
    for (const args of [first, second]) {
      const result = await call(tool, args);
      assert.equal(result.isError, false, JSON.stringify(result));
      assert.equal(isReused(result), false);
    }
  });

test("another key never gets the answer", async () => {
  await call("chat", { prompt: "hi" });
  assert.equal(isReused(await call("chat", { prompt: "hi" }, { key: KEY + "-other" })), false);
  assert.equal(paid.length, 2);
});

test("a catalog that can't be read doesn't make it another request", async () => {
  catalog = [CATALOG[0]];
  await call("chat", { prompt: "hi" });
  store.forEach((_, url) => url.includes("/models/") && store.delete(url));
  catalog = null;
  assert.equal(isReused(await call("chat", { prompt: "hi" })), true);
  assert.equal(paid.length, 1);
});

// --- the same request at the same time ---------------------------------------

test("identical requests at once are one purchase", async () => {
  let open;
  gate = new Promise((resolve) => { open = resolve; });
  const all = [{ prompt: "hi" }, { model: ECO, prompt: "hi" }, { prompt: "hi", web_search: false }]
    .map((args) => call("chat", args));
  const other = call("chat", { prompt: "something else" });
  await until(() => paid.length >= 2);
  await new Promise((r) => setTimeout(r, 20));
  assert.equal(paid.length, 2);
  open();
  const results = await Promise.all(all);
  assert.deepEqual(results.map((result) => result.content[0].text), Array(3).fill(`from ${ECO}`));
  assert.equal(results.filter(isReused).length, 2);
  assert.equal(isReused(await other), false);
  assert.equal(paid.length, 2);
});

test("a failure reaches all who waited and is then forgotten", async () => {
  let open;
  gate = new Promise((resolve) => { open = resolve; });
  answers.push(() => json({ error: { message: "fell over" } }, 500));
  const both = [call("generate_image", { prompt: "x" }), call("generate_image", { prompt: "x" })];
  await until(() => paid.length);
  open();
  for (const result of await Promise.all(both)) {
    assert.equal(result.isError, true);
    assert.match(result.content[0].text, /may already have been billed/);
  }
  assert.equal(paid.length, 1);
  const again = await call("generate_image", { prompt: "x" });
  assert.deepEqual([again.isError, isReused(again), paid.length], [false, false, 2]);
});

test("without a working cache nothing running is left behind", async () => {
  const broken = async () => { throw new Error("no cache"); };
  globalThis.caches = { default: { match: broken, put: broken } };
  for (const count of [1, 2]) {
    assert.equal(isReused(await call("text_to_speech", { text: "hi" })), false);
    assert.equal(paid.length, count);
  }
});

test("a request that never ends holds up the next ones only for a while", async (t) => {
  const { tick, reach, waits } = stopClock(t);
  const args = { text: "stuck" };
  let open;
  gate = new Promise((resolve) => { open = resolve; });
  const stuck = call("text_to_speech", args);
  await reach(() => paid.length === 1);

  let joined;
  call("text_to_speech", args).then((result) => { joined = result; });
  await reach(() => waits.includes(25));
  tick(JOINED);
  await reach(() => joined);
  assert.equal(joined.isError, true);
  assert.match(joined.content[0].text, /already running.*may already have been billed/);
  assert.equal(paid.length, 1);

  tick(SILENT - JOINED);
  const renewed = call("text_to_speech", args);
  await reach(() => paid.length === 2);
  open();
  for (const result of await Promise.all([stuck, renewed])) assert.equal(result.isError, false);
});

test("a joiner drops an abandoned reservation as soon as silence expires", async (t) => {
  const { tick, reach, waits } = stopClock(t);
  const args = { text: "abandoned-mid-wait" };
  let open;
  gate = new Promise((resolve) => { open = resolve; });
  const stuck = call("text_to_speech", args);
  await reach(() => paid.length === 1);

  // Join after 200 s of silence: SILENT (330 s) hits 130 s later, well before JOINED (300 s).
  tick(200_000);
  let joined;
  call("text_to_speech", args).then((result) => { joined = result; });
  await reach(() => waits.includes(25));
  tick(SILENT - 200_000);
  await reach(() => joined);
  assert.equal(joined.isError, true);
  assert.match(joined.content[0].text, /already running.*may already have been billed/);
  assert.equal(paid.length, 1);

  // The zombie was evicted on the spot, so a fresh caller immediately starts anew at the same tick.
  const renewed = call("text_to_speech", args);
  await reach(() => paid.length === 2);
  open();
  for (const result of await Promise.all([stuck, renewed])) assert.equal(result.isError, false);
});

test("a long request keeps its reservation while it makes progress", async (t) => {
  const { tick, reach, waits } = stopClock(t);
  const minutes = 60_000, args = { texts: Array.from({ length: 513 }, (_, i) => `text ${i}`) };
  // Five batches of four minutes each, so that all of it takes longer than a reservation.
  for (let i = 0; i < 10; i++)
    answers.push(async (path, body) => {
      await new Promise((resolve) => setTimeout(resolve, 4 * minutes));
      return answer(path, body);
    });
  const first = call("embed", args);
  for (let batch = 1; batch <= 4; batch++) {
    await reach(() => paid.length === batch);
    tick(4 * minutes);
  }
  await reach(() => paid.length === 5); // 16 minutes have gone.
  const second = call("embed", args);
  await reach(() => waits.includes(25) || paid.length > 5);
  assert.equal(paid.length, 5);
  tick(4 * minutes);
  const firstResult = await first;
  tick(250);
  const secondResult = await second;
  assert.deepEqual([firstResult, secondResult].map(isReused), [false, true]);
  assert.equal(JSON.parse(secondResult.content[0].text).count, 513);
  assert.equal(paid.length, 5);
});

test("an unexpected error is reconstructed cleanly for a joining request", async () => {
  let open;
  gate = new Promise((resolve) => { open = resolve; });
  answers.push(() => ({ get ok() { throw new TypeError("boom"); } }));
  const both = [call("generate_image", { prompt: "err" }), call("generate_image", { prompt: "err" })];
  await until(() => paid.length === 1);
  open();
  const [first, second] = await Promise.all(both);
  assert.equal(first.isError, true);
  assert.equal(second.isError, true);
  assert.equal(first.content[0].text, "Unexpected TypeError: boom");
  assert.equal(second.content[0].text, "Unexpected TypeError: boom");
  assert.equal(paid.length, 1);
});

test("abandoned reservations go without being asked for again", async (t) => {
  t.mock.timers.enable({ apis: ["Date"], now: 0 });
  const running = new Reservations(100), never = new Promise(() => {});
  let progress, finish;
  running.run("abandoned", () => never);
  const alive = running.run("alive", (report) => { progress = report; return new Promise((r) => { finish = r; }); });
  // Entries store only plain JS data (never a Promise or I/O handle).
  const entry = running.find("alive");
  assert.deepEqual(Object.keys(entry).sort(), ["content", "error", "seen", "status"]);
  assert.equal(entry.status, "running");
  assert.equal(JSON.stringify(entry), '{"seen":0,"status":"running","content":null,"error":null}');
  t.mock.timers.setTime(99);
  progress();
  assert.ok(running.find("abandoned"));
  t.mock.timers.setTime(100);
  assert.equal(running.find("something else"), undefined);
  assert.equal(running.size, 1);
  assert.ok(running.find("alive"));

  // One that was given up and ends after all leaves its successor alone.
  t.mock.timers.setTime(199);
  assert.equal(running.find("alive"), undefined);
  const next = running.run("alive", () => never);
  finish("late");
  assert.equal(await alive, "late");
  assert.equal(entry.status, "done");
  assert.equal(entry.content, "late");
  assert.ok(running.find("alive"));
  assert.ok(next);
});

test("Reservations.wait enforces timeout even when Date.now() does not advance", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const set = globalThis.setTimeout, waits = [];
  globalThis.setTimeout = (run, ms, ...rest) => { waits.push(ms); return set(run, ms, ...rest); };
  const running = new Reservations(10_000);
  running.run("frozen", () => new Promise(() => {}));
  const entry = running.find("frozen");
  let failed;
  const waiting = running.wait("frozen", entry, {
    timeoutMs: 200,
    pollMs: [25, 50, 100],
    onTimeout: () => new Error("timed out"),
  }).catch((err) => { failed = err; });
  for (const step of [25, 50, 100, 25]) {
    t.mock.timers.tick(step);
    await new Promise((resolve) => setImmediate(resolve));
  }
  await waiting;
  assert.equal(failed?.message, "timed out");
  assert.deepEqual(waits, [25, 50, 100, 25]);
  // Still below silentMs, so reservation remains for a live slow step.
  assert.equal(running.size, 1);
});

test("Reservations stores plain error fields on failure and wait drops only matching entries", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout", "Date"], now: 0 });
  const running = new Reservations(100, (err) => ({
    name: String(err?.name || "Error"),
    message: String(err?.message || err),
    tool: err instanceof RangeError,
  }));
  let rejectWork;
  const outcome = running.run("k", () => new Promise((_, reject) => { rejectWork = reject; }));
  const entry = running.find("k");
  let caught;
  const waiting = running.wait("k", entry, {
    timeoutMs: 500,
    pollMs: [10],
    onError: (err) => err,
  }).catch((err) => { caught = err; });
  rejectWork(new RangeError("bad range"));
  await assert.rejects(outcome, /bad range/);
  t.mock.timers.tick(10);
  await waiting;
  assert.equal(running.size, 0);
  assert.deepEqual(entry.error, { name: "RangeError", message: "bad range", tool: true });
  assert.deepEqual(caught, { name: "RangeError", message: "bad range", tool: true });

  // drop() refuses to evict a newer replacement entry.
  running.run("z", () => new Promise(() => {}));
  const oldEntry = running.find("z");
  t.mock.timers.tick(100);
  assert.equal(running.find("z"), undefined);
  running.run("z", () => new Promise(() => {}));
  const freshEntry = running.find("z");
  running.drop("z", oldEntry);
  assert.equal(running.find("z"), freshEntry);
});

test("the purchase goes on after its client has gone", async () => {
  const kept = [];
  await call("chat", { prompt: "hi" }, { ctx: { waitUntil: (work) => kept.push(work) } });
  assert.equal(kept.length, 1);
  await kept[0];
});

test("another take is always a new order", async () => {
  for (const new_take of [undefined, true, true]) await call("start_video", { prompt: "waves", new_take });
  assert.equal(paid.length, 3);
});

// --- video status ------------------------------------------------------------

test("the video status says what it needs and how long it waits", async () => {
  const { body } = await send({ jsonrpc: "2.0", id: 1, method: "tools/list" }, { key: "" });
  const { inputSchema } = body.result.tools.find((tool) => tool.name === "opengateway_video_status");
  assert.deepEqual(inputSchema.required, ["job_id"]);
  assert.equal(inputSchema.properties.wait_seconds.maximum, 120);
  for (const [args, words] of [
    [{}, /Missing argument.*job_id/],
    [{ job_id: " " }, /Give the job_id/],
    [{ job_id: "video_1", wait_seconds: 121 }, /at most 120/],
  ]) {
    const result = await call("video_status", args);
    assert.equal(result.isError, true);
    assert.match(result.content[0].text, words);
  }
  const result = await call("video_status", { job_id: "video_1", wait_seconds: 0 });
  assert.equal(JSON.parse(result.content[0].text).status, "in_progress");
});

// --- totals of several models ------------------------------------------------

test("a total is called that only when no charge is missing", async () => {
  const whole = details(await call("chat", { prompt: "hi", models: [ECO, LUNA] }));
  assert.deepEqual([whole.cost_complete, whole.total_cost_usd], [true, 0.0002]);

  const failing = (status) => (path, body) => json({ error: { message: "no" } }, status);
  answers.push(failing(500));
  const doubtful = details(await call("chat", { prompt: "ho", models: [ECO, LUNA] }));
  assert.deepEqual([doubtful.cost_complete, doubtful.known_subtotal_cost_usd], [false, 0.0001]);
  assert.equal("total_cost_usd" in doubtful, false);
  assert.match(doubtful.unknown_costs[0].reason, /may have been billed/);
  assert.match(doubtful.note, /may be higher/);

  answers.push(failing(402));
  const refused = details(await call("chat", { prompt: "hey", models: [ECO, LUNA] }));
  assert.deepEqual([refused.cost_complete, refused.total_cost_usd], [true, 0.0001]);

  answers.push((path, body) => json({ model: body.model,
    choices: [{ message: { content: "x" }, finish_reason: "stop" }] }));
  const unpriced = details(await call("chat", { prompt: "yo", models: [ECO, LUNA] }));
  assert.deepEqual([unpriced.cost_complete, unpriced.known_subtotal_cost_usd], [false, 0.0001]);
  assert.match(unpriced.unknown_costs[0].reason, /price isn't known/);
});

// --- embeddings wire format --------------------------------------------------

test("embeddings send input_type inside extra, never at top level", async () => {
  await call("embed", { texts: ["alpha", "beta"] });
  await call("embed", { texts: ["gamma"], input_type: "query", dimensions: 64 });
  await call("embed", { query: "find", documents: ["doc1", "doc2"] });
  assert.equal(paid.length, 4);
  for (const req of paid) {
    assert.equal(req.path, "/embeddings");
    assert.equal("input_type" in req.body, false);
  }
  assert.deepEqual(paid[0].body.extra, { input_type: "document" });
  assert.deepEqual(paid[1].body.extra, { input_type: "query" });
  assert.equal(paid[1].body.dimensions, 64);
  assert.deepEqual(paid[2].body.extra, { input_type: "query" });
  assert.deepEqual(paid[3].body.extra, { input_type: "document" });
});

// --- malformed messages & keyless HTTP statuses ------------------------------

test("malformed messages get a JSON-RPC error", async () => {
  for (const params of [["x"], "x", 7, true, 0, ""])
    for (const method of ["tools/call", "tools/list"])
      for (const key of [KEY, ""]) {
        const reply = await send({ jsonrpc: "2.0", id: 1, method, params }, { key });
        assert.equal(reply.status, 200);
        assert.equal(reply.body.error.code, -32602);
        assert.equal(reply.headers.get("www-authenticate"), null);
      }
  // Keyless unknown tool is -32602 (HTTP 200); keyless known tool is -32001 (HTTP 401).
  const unknown = await send({ jsonrpc: "2.0", id: 2, method: "tools/call",
    params: { name: "no_such_tool", arguments: {} } }, { key: "" });
  assert.equal(unknown.status, 200);
  assert.equal(unknown.body.error.code, -32602);
  assert.equal(unknown.headers.get("www-authenticate"), null);

  const missingKey = await send({ jsonrpc: "2.0", id: 3, method: "tools/call",
    params: { name: "opengateway_credits", arguments: {} } }, { key: "" });
  assert.equal(missingKey.status, 401);
  assert.equal(missingKey.body.error.code, -32001);
  assert.match(missingKey.headers.get("www-authenticate"), /Bearer/);

  // Keyless tools/call notification returns 202 empty body.
  const note = await send({ jsonrpc: "2.0", method: "tools/call",
    params: { name: "opengateway_credits", arguments: {} } }, { key: "" });
  assert.deepEqual([note.status, note.body], [202, null]);

  for (const message of ["text", 7, null, {}])
    assert.equal((await send(message)).body.error.code, -32600);
  for (const params of [undefined, null, []])
    assert.ok((await send({ jsonrpc: "2.0", id: 1, method: "tools/list", params })).body.result.tools);
  assert.equal(paid.length, 0);
});
