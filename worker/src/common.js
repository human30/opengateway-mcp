// Models, prices and helpers. Mirrors the constants and price functions of
// scripts/opengateway_mcp/api.py.
export class ToolError extends Error {}

// An error answer of OpenGateway. `said` is its own message in it.
export class HttpFailure extends ToolError {
  constructor(message, { status, code, maybeBilled, said }) {
    super(message);
    Object.assign(this, { status, code, maybeBilled, said });
  }
}

export const MAYBE_BILLED =
  "It was not sent again, because it may already have been billed. Tell the user before repeating it; " +
  "opengateway_credits shows the balance.";
export const unanswered = (reason) =>
  new ToolError(`OpenGateway's answer never arrived in full (${reason}). ${MAYBE_BILLED}`);

export const DEFAULTS = {
  chat: "deepseek/deepseek-v4.1-flash-eco",
  image: "sionic-ai/flux-3-image-klein",
  tts: "sionic-ai/qwen3-tts-1.7b",
  stt: "sionic-ai/qwen3-asr-1.7b",
  video: "minimax/MiniMax-H3",
  decideText: "sionic-ai/decider-4b",
  decideImage: "sionic-ai/jev-omni",
  embed: "sionic-ai/comsat-embed-ko-8b-preview",
};
// Who answers when the asked model is blocked, in this order.
export const CHAT_FALLBACKS = ["openai/gpt-6-luna", "anthropic/claude-haiku-5-5"];

// The catalog says 0 for models billed per unit and leaves out what a web search costs, so these
// come from the models' own pages, read on these dates.
export const UNIT_PRICES_DATE = "2026-12-26";
export const UNIT_PRICES = {
  "sionic-ai/qwen3-tts-1.7b": [10 / 1e6, "$10 per 1M characters"],
  "sionic-ai/qwen3-asr-1.7b": [0.002, "$0.002 per minute of audio"],
  "sionic-ai/flux-3-image-klein": [0.01, "$0.010 per image"],
  "sionic-ai/sensenova-u1.6": [0.03, "$0.030 per image"],
};
export const SEARCH_PRICES_DATE = "2026-12-29";
export const SEARCH_PRICES = {
  "deepseek/deepseek-v4.1-flash-eco": "$0.007",
  "openai/gpt-6-luna": "$0.010",
};

export const text = (v) => ({ type: "text", text: typeof v === "string" ? v : JSON.stringify(v) });
const number = (v) => parseFloat(v) || 0;
// A price per token, or null when it isn't known. That is not the same as "0", which is free.
const rate = (v) => Number.isFinite(parseFloat(v)) ? parseFloat(v) : null;
// The catalog's "0" means free only for models billed by tokens; others have their price elsewhere.
const chats = (model) =>
  (model.endpoints || []).some((name) => ["chat_completions", "responses"].includes(name));
const round = (v, digits) => Math.round(v * 10 ** digits) / 10 ** digits;
const dollars = (v) =>
  `$${v < 1 ? v.toFixed(4).replace(/0+$/, "").replace(/\.$/, "") : v.toFixed(2)}`;

export function priceText(model) {
  const pricing = model.pricing || {};
  const seconds = pricing.video_per_second;
  if (seconds && Object.keys(seconds).length)
    return Object.entries(seconds).map(([size, p]) => `${dollars(number(p))} per second at ${size}`).join(", ");
  const prompt = rate(pricing.prompt), completion = rate(pricing.completion);
  if (prompt || completion || (chats(model) && (prompt ?? completion) !== null)) {
    const shown = (price) => price === null ? "unknown" : dollars(price * 1e6);
    const out = completion || chats(model) ? `, ${shown(completion)} out` : "";
    const discount = pricing.discount_percent ? ` (${pricing.discount_percent}% off included)` : "";
    return `${shown(prompt)} in${out} per 1M tokens${discount}`;
  }
  if (UNIT_PRICES[model.id]) return `${UNIT_PRICES[model.id][1]} (its page on ${UNIT_PRICES_DATE})`;
  return `not in the catalog; see https://opengateway.ai/models/${model.id}`;
}

export const searchPrice = (model) => SEARCH_PRICES[model]
  ? `${SEARCH_PRICES[model]} per search on top (its page on ${SEARCH_PRICES_DATE})`
  : `a search costs extra; see https://opengateway.ai/models/${model}`;

// The cost as OpenGateway reports it, else worked out, else the price in words. `units` are
// characters, pictures or seconds, whichever the model is billed by. When only some of the tokens
// have a known price, their cost is a subtotal and `unpriced` names the others.
export function costOf(entry, { units = 0, size = "", usage = null } = {}) {
  if (usage && usage.cost != null) return { cost_usd: usage.cost };
  const unit = UNIT_PRICES[entry.id];
  if (unit) return units ? { estimated_cost_usd: round(unit[0] * units, 8) } : { price: priceText(entry) };
  const pricing = entry.pricing || {};
  for (const [name, price] of Object.entries(pricing.video_per_second || {}))
    if (name.toLowerCase() === size.toLowerCase())
      return { estimated_cost_usd: round(number(price) * units, 4) };
  const cached = number((usage?.prompt_tokens_details || usage?.input_tokens_details)?.cached_tokens);
  const billed = [
    ["input tokens", number(usage?.prompt_tokens ?? usage?.input_tokens) - cached, rate(pricing.prompt)],
    ["input tokens", cached, rate(pricing.input_cache_read) ?? rate(pricing.prompt)],
    ["output tokens", number(usage?.completion_tokens ?? usage?.output_tokens), rate(pricing.completion)],
  ].filter(([, count]) => count);
  const unpriced = [...new Set(billed.filter(([, , price]) => price === null).map(([name]) => name))];
  const total = billed.reduce((all, [, count, price]) => all + count * (price ?? 0), 0);
  if (unpriced.length && total) return { estimated_known_subtotal_cost_usd: round(total, 8), unpriced };
  if (!unpriced.length && (total || (billed.length && chats(entry))))
    return { estimated_cost_usd: round(total, 8) };
  return { price: priceText(entry) };
}

// A rough count, rather too high than too low: four letters a token, or one other sign.
function aboutTokens(words) {
  let plain = 0, other = 0;
  for (const sign of words) sign < "\x80" ? plain++ : other++;
  return Math.floor(plain / 4) + other + 1;
}

// The answer to estimate_only. `words` are what a model billed by tokens reads and `limit` is the
// most it may write.
export function estimate(entry, { units = 0, size = "", words = "", limit = 0 } = {}) {
  const result = { estimate_only: "Only a price. Nothing was sent to a model or billed.", model: entry.id,
    ...costOf(entry, { units, size }) };
  if (words && "price" in result) {
    const tokens = aboutTokens(words);
    const read = costOf(entry, { usage: { input_tokens: tokens } });
    if ("estimated_cost_usd" in read) {
      result.about_input_tokens = tokens;
      result.estimated_input_cost_usd = read.estimated_cost_usd;
      if (limit) {
        const full = costOf(entry, { usage: { input_tokens: tokens, output_tokens: limit } });
        if ("estimated_cost_usd" in full) result.estimated_cost_at_full_length_usd = full.estimated_cost_usd;
        else result.unpriced = ["output tokens"];
      }
    }
  }
  return result;
}

// Up to three IDs that look like a mistyped or informal one.
export function closeNames(wanted, known) {
  const pairs = (name) => {
    const letters = name.toLowerCase().replace(/[^a-z0-9]/g, "");
    return new Set(Array.from({ length: Math.max(0, letters.length - 1) }, (_, i) => letters.slice(i, i + 2)));
  };
  const last = (name) => name.split("/").pop();
  const likeness = (name) => {
    let best = 0;
    for (const a of [pairs(wanted), pairs(last(wanted))])
      for (const b of [pairs(name), pairs(last(name))])
        if (a.size && b.size)
          best = Math.max(best, 2 * [...a].filter((p) => b.has(p)).length / (a.size + b.size));
    return best;
  };
  return known.map((name) => [likeness(name), name]).filter(([score]) => score >= 0.5)
    .sort((a, b) => b[0] - a[0] || (a[1] < b[1] ? -1 : 1)).slice(0, 3).map(([, name]) => name);
}
