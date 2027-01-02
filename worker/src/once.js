// The paid requests that are running in this isolate. Nothing here knows about OpenGateway.

// JSON that doesn't depend on the order in which an object's keys were written. Arrays keep theirs.
export function canonical(value) {
  if (Array.isArray(value)) return `[${value.map((item) => canonical(item ?? null)).join(",")}]`;
  if (!value || typeof value !== "object") return JSON.stringify(value);
  const names = Object.keys(value).filter((name) => value[name] !== undefined).sort();
  return `{${names.map((name) => `${JSON.stringify(name)}:${canonical(value[name])}`).join(",")}}`;
}

// A reservation holds for as long as its request makes progress. When Cloudflare ends a request
// early, its promise never settles, so silence is the only sign of that. `silentMs` has to be
// longer than any single step of a request may take, or one that still runs would lose its own.
export class Reservations {
  #entries = new Map();
  constructor(silentMs) { this.silentMs = silentMs; }
  get size() { return this.#entries.size; }

  // The running request with this fingerprint, if there is one. Drops all abandoned ones.
  find(key) {
    const now = Date.now();
    for (const [name, entry] of this.#entries)
      if (now - entry.seen >= this.silentMs) this.#entries.delete(name);
    return this.#entries.get(key);
  }

  // Reserve `key` for `work(progress)`, which calls `progress` at every step. Returns its promise.
  run(key, work) {
    const entry = { seen: Date.now() };
    this.#entries.set(key, entry);
    entry.outcome = (async () => {
      try { return await work(() => { entry.seen = Date.now(); }); } finally {
        if (this.#entries.get(key) === entry) this.#entries.delete(key);
      }
    })();
    return entry.outcome;
  }
}
