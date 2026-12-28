// The hosted Worker behind stdio, so that stdio_client.py can talk to it like to the local server.
// OPENGATEWAY_BASE_URL is the fake gateway that stands in for apis.opengateway.ai.
import { createInterface } from "node:readline";
import worker from "../worker/src/index.js";

const store = new Map();
globalThis.caches = { default: {
  match: async (request) => store.get(request.url)?.clone(),
  put: async (request, response) => { store.set(request.url, response.clone()); },
} };
const realFetch = globalThis.fetch;
globalThis.fetch = (url, init) =>
  realFetch(String(url).replace("https://apis.opengateway.ai/v1", process.env.OPENGATEWAY_BASE_URL), init);

const pending = new Set();
let number = 0;
createInterface({ input: process.stdin }).on("line", async (line) => {
  const request = new Request("https://og-mcp.test/mcp", {
    method: "POST",
    body: line,
    headers: {
      "Content-Type": "application/json",
      "CF-Connecting-IP": String(number++), // So that the rate limit stays out of the way.
      Authorization: `Bearer ${process.env.OPENGATEWAY_API_KEY}`,
    },
  });
  const reply = await worker.fetch(request, {}, { waitUntil: (work) => pending.add(work) });
  const answer = await reply.text();
  if (answer) process.stdout.write(answer + "\n");
});
