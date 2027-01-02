// The paid requests that are running in this isolate. Nothing here knows about OpenGateway.

// JSON that doesn't depend on the order in which an object's keys were written. Arrays keep theirs.
export function canonical(value) {
  if (Array.isArray(value)) return `[${value.map((item) => canonical(item ?? null)).join(",")}]`;
  if (!value || typeof value !== "object") return JSON.stringify(value);
  const names = Object.keys(value).filter((name) => value[name] !== undefined).sort();
  return `{${names.map((name) => `${JSON.stringify(name)}:${canonical(value[name])}`).join(",")}}`;
}

export const POLL_MS = [25, 50, 100, 250];

const defaultError = (err) => ({
  name: String(err?.name || "Error"),
  message: String(err?.message || err),
  tool: false,
});

// A reservation holds for as long as its request makes progress. Entries hold only plain JS data
// (never a Promise or I/O handle), so a second request polls within its own request context. When
// Cloudflare ends a request early, its `finally` never runs, so silence is the only sign of that.
// `silentMs` has to be longer than any single step of a request may take, or one that still runs
// would lose its own.
export class Reservations {
  #entries = new Map();
  #packError;
  constructor(silentMs, packError = defaultError) {
    this.silentMs = silentMs;
    this.#packError = packError;
  }
  get size() { return this.#entries.size; }

  // The running request with this fingerprint, if there is one. Drops all abandoned ones.
  find(key) {
    const now = Date.now();
    for (const [name, entry] of this.#entries)
      if (now - entry.seen >= this.silentMs) this.#entries.delete(name);
    return this.#entries.get(key);
  }

  // Drop an entry only if it is still the active reservation for `key`.
  drop(key, entry) {
    if (this.#entries.get(key) === entry) this.#entries.delete(key);
  }

  // Reserve `key` for `work(progress)`, which calls `progress` at every step. Returns a promise
  // for the starting request only; `#entries` keeps only plain JS state.
  run(key, work) {
    const entry = { seen: Date.now(), status: "running", content: null, error: null };
    this.#entries.set(key, entry);
    return (async () => {
      try {
        const result = await work(() => { entry.seen = Date.now(); });
        entry.content = result;
        entry.status = "done";
        return result;
      } catch (err) {
        entry.error = this.#packError(err);
        entry.status = "failed";
        throw err;
      } finally {
        this.drop(key, entry);
      }
    })();
  }

  // Poll a running entry using only the caller's own `setTimeout` timers.
  async wait(key, entry, {
    timeoutMs = this.silentMs,
    pollMs = POLL_MS,
    onError = (err) => Object.assign(new Error(err?.message || "unknown error"), { name: err?.name || "Error" }),
    onTimeout = () => new Error("Timed out waiting for reservation"),
  } = {}) {
    const delays = Array.isArray(pollMs) && pollMs.length ? pollMs : [Number(pollMs) || 25];
    const started = Date.now();
    let slept = 0, step = 0;
    while (true) {
      if (entry.status === "done") return entry.content;
      if (entry.status === "failed") throw onError(entry.error);
      const now = Date.now();
      const silent = Math.max(0, now - entry.seen);
      const elapsed = Math.max(0, now - started, slept);
      if (silent >= this.silentMs) {
        this.drop(key, entry);
        throw onTimeout();
      }
      if (elapsed >= timeoutMs) throw onTimeout();
      const delay = delays[Math.min(step, delays.length - 1)];
      const pause = Math.max(1, Math.min(delay, timeoutMs - elapsed, this.silentMs - silent));
      await new Promise((resolve) => setTimeout(resolve, pause));
      slept += pause;
      step++;
    }
  }
}
