// One chat request: who may answer it, how it is sent and how the streamed answer is read.
// Mirrors scripts/opengateway_mcp/chat.py.
import {
  CHAT_FALLBACKS, DEFAULTS, HttpFailure, SEARCH_PRICES, ToolError, costOf, estimate, priceText,
  searchPrice, unanswered,
} from "./common.js";

// OpenGateway's pages name the search tool in two ways.
const SEARCH_TOOLS = ["web_search", "web_search_preview"];
const BLOCKED = ["model_access_denied", "unsupported_endpoint", "concurrency_limit_exceeded", "overloaded"];

// Those who may stand in for `model` as far as the caller says, whether or not the key can use them.
export function standIns(model, args) {
  // Nobody chose the default ones, so none of them may search at a price that isn't known here.
  const wanted = args.fallbacks ??
    CHAT_FALLBACKS.filter((m) => args.web_search !== true || m in SEARCH_PRICES);
  return wanted.includes("none") ? [] : [...new Set(wanted)].filter((m) => m !== model);
}

// The asked model with those that may stand in for it, and whether they need /responses.
export async function lineUp(api, model, args) {
  const search = args.web_search === true, chosen = args.fallbacks;
  const spare = standIns(model, args);
  let catalog;
  try { catalog = await api.models(); } catch { return { line: [model, ...spare], responses: search }; }
  const serves = new Map(catalog.filter((m) => String(m.status).toLowerCase() !== "retired")
    .map((m) => [m.id, m.endpoints || []]));
  // Asked for on the wrong endpoint, a model would be passed over though nothing blocks it.
  const own = serves.get(model)?.length ? serves.get(model) : ["chat_completions"];
  const responses = search || (!own.includes("chat_completions") && own.includes("responses"));
  const endpoint = responses ? "responses" : "chat_completions";
  const unfit = spare.filter((m) => !(serves.get(m) || []).includes(endpoint));
  if (unfit.length && chosen)
    throw new ToolError(`${unfit[0]} can't stand in here: this key can't use it, or it isn't on ` +
      `/${endpoint} like ${model}. Nothing was sent. Pick another with opengateway_models.`);
  return { line: [model, ...spare.filter((m) => !unfit.includes(m))], responses };
}

function request(args, prompt, images, line, responses, searchTool) {
  const body = { model: line[0], stream: true };
  if (line.length > 1) body.extra = { fallbacks: line.slice(1) };
  if (args.temperature != null) body.temperature = args.temperature;
  if (responses) {
    const parts = images.map((url) => ({ type: "input_image", image_url: url }));
    parts.push({ type: "input_text", text: prompt });
    body.input = [{ type: "message", role: "user", content: parts }];
    if (args.system) body.instructions = args.system;
    if (args.max_output_tokens) body.max_output_tokens = args.max_output_tokens;
    if (args.reasoning_effort) body.reasoning = { effort: args.reasoning_effort };
    if (args.json) body.text = { format: { type: "json_object" } };
    // Without "required" the model may answer from memory and make up addresses.
    if (searchTool) Object.assign(body, { tools: [{ type: searchTool }], tool_choice: "required" });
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
}

// The answer of the first model in `line` that isn't blocked. Once a model was tried, OpenGateway
// itself goes on to the next one. What is sent again here was refused before any model started,
// so nothing is paid twice.
export async function ask(api, args, prompt, images, { line, responses }) {
  const asked = line[0], search = args.web_search === true;
  const names = search ? SEARCH_TOOLS : [""];
  let tools = names, facts;
  while (!facts) {
    try {
      const [path, body] = request(args, prompt, images, line, responses, tools[0]);
      facts = await read(await api.post(path, body));
    } catch (e) {
      if (!(e instanceof HttpFailure) || e.maybeBilled) throw e;
      const noSearch = search && [400, 422].includes(e.status) && /tool|search/i.test(e.said);
      if (e.code === "unsupported_endpoint" && !responses) responses = true;
      else if (noSearch && tools.length > 1) tools = tools.slice(1);
      else if (line.length > 1 && (noSearch || await isBlocked(e, api, line[0]))) {
        line = line.slice(1);
        tools = names;
      } else throw e;
    }
  }
  const model = whoAnswered(String(facts.model || ""), line);
  facts.model = model || facts.model || line[0];
  if (model && model !== asked) facts.instead_of = asked;
  return facts;
}

// Whether `model` was refused before it started, for a reason that another may not have.
async function isBlocked(failure, api, model) {
  if (failure.code === "model_not_found") // A mistyped model has to stay an error.
    return model === DEFAULTS.chat || Boolean((await api.entry(model)).listed);
  return BLOCKED.includes(failure.code);
}

// The model in `line` that an answer names, with or without its maker and its date.
function whoAnswered(said, line) {
  const name = said.split("/").pop().replace(/-20\d\d-?\d\d-?\d\d$/, "");
  return line.find((model) => name === model.split("/").pop()) || "";
}

// The JSON payloads of an event stream; a plain JSON answer counts as one event.
function events(reply, raw) {
  if (!(reply.headers.get("Content-Type") || "").toLowerCase().startsWith("text/event-stream"))
    return [JSON.parse(raw)];
  const found = [];
  for (const line of raw.split("\n")) {
    if (!line.startsWith("data:")) continue;
    const data = line.slice(5).trim();
    if (data === "[DONE]") { found.push({ done: true }); break; }
    try { found.push(JSON.parse(data)); } catch { /* not ours */ }
  }
  return found.filter((event) => event && typeof event === "object");
}

// Collect a streamed answer of either endpoint.
async function read(reply) {
  const facts = {};
  let said = "", ended = false, trouble = "", found = [];
  try { found = events(reply, await reply.text()); } catch (e) { throw unanswered(e.name); }
  for (const event of found) {
    const kind = String(event.type || "");
    if (event.error || ["error", "response.failed"].includes(kind)) {
      const error = event.error || event.response?.error || event;
      trouble = String((typeof error === "object" ? error.message : error) || "the model failed").slice(0, 400);
      break;
    }
    if (event.done) { ended = true; break; }
    if (kind === "response.output_text.delta") said += event.delta || "";
    else if (kind.startsWith("response.") || event.object === "response") {
      const response = kind ? event.response : event;
      if (!response || typeof response !== "object") continue;
      for (const name of ["id", "model", "usage"]) if (response[name]) facts[name] = response[name];
      if (!["", "response.completed", "response.incomplete"].includes(kind)) continue;
      facts.finish = response.status || "completed";
      if (facts.finish === "incomplete") facts.finish = response.incomplete_details?.reason || "incomplete";
      const output = (response.output || []).filter((item) => item && typeof item === "object");
      const parts = output.flatMap((item) => item.content || []).filter((p) => p?.type === "output_text");
      if (!said) said = parts.map((p) => p.text || "").join("");
      const links = parts.flatMap((p) => p.annotations || []).map((note) => note?.url).filter(Boolean);
      if (links.length) facts.sources = [...new Set(links)];
      const searches = output.filter((item) => item.type === "web_search_call").length;
      if (searches) facts.searches = searches;
      ended = true;
    } else {
      for (const name of ["id", "model", "usage"]) if (event[name]) facts[name] = event[name];
      for (const choice of event.choices || []) {
        const content = (choice.delta || choice.message || {}).content;
        said += Array.isArray(content) ? content.map((p) => p?.text || "").join("") : content || "";
        if (choice.finish_reason) { facts.finish = choice.finish_reason; ended = true; }
      }
    }
  }
  if (trouble || !ended || !(said || facts.finish)) {
    const lookup = facts.id ? ` opengateway_generation_cost with ${facts.id} shows it.` : "";
    throw new ToolError(`The answer broke off (${trouble || "the stream ended early"}). It may already have ` +
      `been billed, so it was not asked again.${lookup}` + (said ? ` Received so far:\n${said.slice(0, 30000)}` : ""));
  }
  facts.text = said;
  if (["length", "max_output_tokens"].includes(facts.finish))
    facts.note = "Cut off at the token limit; raise max_output_tokens if it matters.";
  return facts;
}

// What the caller hears about an answer: who gave it, what it cost and what to be careful with.
export async function aboutAnswer(api, facts, args) {
  const { usage, id, model, note } = facts;
  const entry = await api.entry(model), search = args.web_search === true;
  const details = { model, usage: usage ?? null, generation_id: id ?? null, finish: facts.finish,
    ...costOf(entry, { usage }) };
  for (const name of ["instead_of", "searches", "sources"]) if (facts[name]) details[name] = facts[name];
  const notes = [note];
  if (facts.instead_of)
    notes.push(`${facts.instead_of} could not answer, so ${model} did, at ${priceText(entry)} instead of ` +
      `${priceText(await api.entry(facts.instead_of))}. Tell the user.`);
  if (details.unpriced)
    notes.push(`The estimate leaves out the ${details.unpriced.join(" and ")}, whose price isn't known here.`);
  if (search && !facts.searches && !facts.sources)
    notes.push("Nothing shows that the model searched the web; don't call this current.");
  else if (search && !("cost_usd" in details))
    notes.push(`The estimate leaves out the web search: ${searchPrice(model)}. ` +
      `opengateway_generation_cost with ${id} shows the total.`);
  if (notes.some(Boolean)) details.note = notes.filter(Boolean).join(" ");
  return details;
}

// The models to compare, or an empty list when one is asked.
export function compared(args) {
  const models = [...new Set(args.models || [])];
  if (models.length && (args.model || args.fallbacks?.length))
    throw new ToolError("Give models alone, without model or fallbacks. Nothing was sent.");
  if (models.length === 1)
    throw new ToolError("models needs two different models or more. Nothing was sent.");
  return models;
}

// All answers under each other. One model's failure doesn't lose what the others said.
export async function askAll(one, lines, search) {
  const found = await Promise.all(lines.map((line) => one(line).catch((e) => ({
    error: e instanceof ToolError ? e.message : `Unexpected ${e.name}: ${e.message}`,
    maybe_billed: e.maybeBilled ?? true, // False only when it is certain that it cost nothing.
  }))));
  const whole = found.map(({ words, error }, i) => `## ${lines[i].line[0]}\n\n` +
    (error ? `(No answer. ${error})` : words || "(The model returned no text.)")).join("\n\n");
  if (found.every((item) => item.error)) throw new ToolError(`No model answered.\n\n${whole}`);
  const answers = found.map(({ details, error, maybe_billed }, i) =>
    error ? { model: lines[i].line[0], error, maybe_billed } : details);
  return { words: whole, details: { answers, ...totalOf(answers, search) } };
}

// What `rows` cost together, called a total only when no charge is missing from it.
function totalOf(rows, search) {
  const unknown = [], known = [];
  let exact = true;
  for (const row of rows) {
    const reasons = [], estimated = row.estimated_cost_usd ?? row.estimated_known_subtotal_cost_usd;
    if (row.error) {
      if (row.maybe_billed) reasons.push("the request failed and may have been billed");
    } else if ("cost_usd" in row) known.push(row.cost_usd);
    else if (estimated != null) {
      known.push(estimated);
      exact = false;
      if (row.unpriced) reasons.push(`the price of its ${row.unpriced.join(" and ")} isn't known here`);
      if (search) reasons.push("the estimate leaves out the web search");
    } else reasons.push("the price isn't known here");
    if (reasons.length) unknown.push({ model: row.model, reason: reasons.join("; ") });
  }
  const result = { cost_complete: !unknown.length };
  if (known.length)
    result[`${exact ? "" : "estimated_"}${unknown.length ? "known_subtotal" : "total"}_cost_usd`] = sum(known);
  if (unknown.length) {
    result.unknown_costs = unknown;
    result.note = "Not all costs are known, so the real total may be higher; see unknown_costs. " +
      "opengateway_credits shows the balance.";
  }
  return result;
}

const sum = (costs) => Math.round(costs.reduce((all, cost) => all + (Number(cost) || 0), 0) * 1e8) / 1e8;

export async function chatPrice(api, args, lines, prompt, images, several) {
  const rows = [], spare = [];
  for (const { line } of lines)
    rows.push(estimate(await api.entry(line[0]),
      { words: prompt + (args.system || ""), limit: args.max_output_tokens }));
  for (const id of lines[0].line.slice(1)) spare.push({ model: id, price: priceText(await api.entry(id)) });
  if (args.web_search === true) for (const row of [...rows, ...spare]) row.web_search = searchPrice(row.model);
  const notes = images.length
    ? ["The pictures are billed as input tokens too and aren't counted here."] : [];
  const noted = () => notes.length ? { note: notes.join(" ") } : {};
  if (!several) return { ...rows[0], ...noted(), if_blocked: spare };
  const { estimate_only } = rows[0], total = {};
  const wanted = ["estimated_input_cost_usd"];
  if (args.max_output_tokens) wanted.push("estimated_cost_at_full_length_usd");
  // A sum that leaves a model out must not pass for the price of all.
  for (const name of wanted) {
    const priced = rows.filter((row) => name in row);
    if (priced.length)
      total[`${priced.length < rows.length ? "known_subtotal" : "total"}_${name}`] =
        sum(priced.map((row) => row[name]));
  }
  const unpriced = rows.filter((row) => !wanted.every((name) => name in row)).map((row) => row.model);
  if (unpriced.length) {
    total.unpriced_models = unpriced;
    notes.push(`Not every price of ${unpriced.join(", ")} is known here; a known subtotal leaves that out.`);
  }
  if (Object.keys(total).length && args.web_search === true)
    notes.push("Web searches cost extra and aren't in the sums.");
  for (const row of rows) delete row.estimate_only;
  return { estimate_only, models: rows, ...total, ...noted() };
}
