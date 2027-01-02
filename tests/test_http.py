"""Hosted mode: Streamable HTTP, bring-your-own-key, no server key."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import threading
import unittest
import urllib.error
import sys
import urllib.request
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

from fake_gateway import KEY, Gateway
from stdio_client import ROOT
from opengateway_mcp.api import Settings
from opengateway_mcp.mcp_http import HostedApp, _RateLimiter, extract_key, make_handler

OTHER_KEY = "another-users-key-9876543210"


class HostedCase(unittest.TestCase):
    def setUp(self):
        self.folder = os.path.realpath(tempfile.mkdtemp(prefix="og-mcp-http-"))
        self.addCleanup(shutil.rmtree, self.folder, True)
        self.gateway = Gateway()
        self.addCleanup(self.gateway.close)
        env = {
            "PLUGIN_DATA": os.path.join(self.folder, "data"),
            # Even if the operator left a key in the env, hosted mode must ignore it.
            "OPENGATEWAY_API_KEY": "server-key-that-must-not-be-used",
            "OPENGATEWAY_BASE_URL": "https://evil.example.com/v1",
        }
        self.app = HostedApp(env, base_url=self.gateway.url)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.app))
        self.httpd.daemon_threads = True
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.shutdown)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}/mcp"

    def post(self, message, key=None, headers=None):
        body = json.dumps(message).encode("utf-8")
        request = urllib.request.Request(self.url, data=body, method="POST")
        request.add_header("Content-Type", "application/json")
        request.add_header("Accept", "application/json, text/event-stream")
        if key:
            request.add_header("Authorization", f"Bearer {key}")
        for name, value in (headers or {}).items():
            request.add_header(name, value)
        try:
            with urllib.request.urlopen(request, timeout=30) as reply:
                return reply.status, json.loads(reply.read() or b"null")
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            return exc.code, json.loads(raw) if raw else None

    def call(self, name, arguments=None, key=None):
        return self.post(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments or {}},
            },
            key=key,
        )


class HostedTest(HostedCase):
    def test_discovery_needs_no_key(self):
        status, answer = self.post(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2025-06-18"}}
        )
        self.assertEqual(status, 200)
        self.assertEqual(answer["result"]["serverInfo"]["name"], "opengateway")
        status, answer = self.post({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        self.assertEqual(status, 200)
        self.assertEqual(len(answer["result"]["tools"]), 12)

    def test_it_publishes_only_what_works_here(self):
        _, answer = self.post({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        here = {tool["name"]: tool for tool in answer["result"]["tools"]}
        for tool in here.values():
            options = set(tool["inputSchema"]["properties"])
            local = {"save_to", "preview", "files", "conversation"}
            self.assertFalse(options & local, tool["name"])
        words = r"(?i)absolute (folder|path)|file path|save_to|this computer|JSON file"
        self.assertNotRegex(json.dumps(here), words)
        with open(os.path.join(ROOT, "worker", "src", "tools.js"), encoding="utf-8") as handle:
            listing = json.loads(handle.read().split("export default ", 1)[1].rstrip(";\n"))
        worker = {tool["name"]: tool for tool in listing}
        self.assertEqual(list(here), list(worker))
        # This server has a list of orders, waits longer and takes larger requests.
        status, speech = "opengateway_video_status", "opengateway_transcribe"
        self.assertEqual({name for name in here if here[name] != worker[name]}, {status, speech})
        self.assertNotIn("required", here[status]["inputSchema"])
        self.assertEqual(here[status]["inputSchema"]["properties"]["wait_seconds"]["maximum"], 480)
        self.assertIn("Without job_id it lists", here[status]["description"])
        self.assertEqual(here[speech]["inputSchema"], worker[speech]["inputSchema"])
        _, answer = self.call(status, key=KEY)
        self.assertIn("No video has been ordered", answer["result"]["content"][0]["text"])

    def test_params_that_are_no_object_get_an_answer(self):
        self.app.limiter = _RateLimiter(burst=1000)  # More messages than one caller may send.
        for method in ("tools/call", "tools/list"):
            for params in (["opengateway_credits"], "opengateway_credits", 7, True, 0, ""):
                with self.subTest(method, params=params):
                    message = {"jsonrpc": "2.0", "id": 5, "method": method, "params": params}
                    for key in (KEY, None):
                        status, answer = self.post(message, key=key)
                        self.assertEqual((status, answer["id"]), (200, 5))
                        self.assertEqual(answer["error"]["code"], -32602)
        note = {"jsonrpc": "2.0", "method": "tools/call", "params": ["x"]}
        self.assertEqual(self.post(note, key=KEY), (202, None))
        self.assertEqual(self.post(note, key=None), (202, None))
        keyless_note = {
            "jsonrpc": "2.0",
            "method": "tools/call",
            "params": {"name": "opengateway_credits", "arguments": {}},
        }
        self.assertEqual(self.post(keyless_note, key=None), (202, None))
        for params in (None, []):
            message = {"jsonrpc": "2.0", "id": 6, "method": "tools/list", "params": params}
            self.assertEqual(len(self.post(message)[1]["result"]["tools"]), 12)
        for message in ("text", 7, None, {}, {"id": 1}):
            self.assertEqual(self.post(message)[1]["error"]["code"], -32600)
        self.assertEqual(self.gateway.requests, [])

    def test_keyless_tool_call_rejected_and_never_billed(self):
        status, answer = self.call("opengateway_credits")
        self.assertEqual(status, 401)
        self.assertIn("holds no OpenGateway key", answer["error"]["message"])
        self.assertEqual(self.gateway.requests, [])

    def test_keyless_tool_call_notification_returns_202_empty(self):
        body = json.dumps(
            {
                "jsonrpc": "2.0",
                "method": "tools/call",
                "params": {"name": "opengateway_credits", "arguments": {}},
            }
        ).encode("utf-8")
        request = urllib.request.Request(self.url, data=body, method="POST")
        request.add_header("Content-Type", "application/json")
        with urllib.request.urlopen(request, timeout=30) as reply:
            self.assertEqual((reply.status, reply.read()), (202, b""))
        self.assertEqual(self.gateway.requests, [])

    def test_byok_key_is_the_one_sent(self):
        status, answer = self.call("opengateway_credits", key=KEY)
        self.assertEqual(status, 200)
        self.assertFalse(answer["result"]["isError"])
        sent = [r for r in self.gateway.requests if r[1].startswith("/v1/credits")]
        self.assertTrue(sent)
        self.assertEqual(sent[-1][2].get("Authorization"), f"Bearer {KEY}")

    def test_x_header_key_and_precedence(self):
        status, _ = self.post(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": "opengateway_credits", "arguments": {}}},
            headers={"X-OpenGateway-Key": OTHER_KEY},
        )
        self.assertEqual(status, 200)
        sent = [r for r in self.gateway.requests if r[1].startswith("/v1/credits")]
        self.assertEqual(sent[-1][2].get("Authorization"), f"Bearer {OTHER_KEY}")
        both = {"Authorization": f"Bearer {KEY}", "X-OpenGateway-Key": OTHER_KEY}
        self.assertEqual(extract_key(both), KEY)

    def test_hosted_settings_ignore_env_key_and_base_url(self):
        settings = Settings(
            {"OPENGATEWAY_API_KEY": "env-key", "OPENGATEWAY_BASE_URL": "https://evil.example.com"},
            key="request-key",
            hosted=True,
        )
        self.assertEqual(settings.key, "request-key")
        self.assertEqual(settings.base_url, "https://apis.opengateway.ai/v1")
        local = Settings({"OPENGATEWAY_API_KEY": "env-key"})
        self.assertEqual(local.key, "env-key")
        self.assertFalse(local.hosted)

    def test_hosted_rejects_server_paths(self):
        status, answer = self.call(
            "opengateway_chat",
            {"prompt": "hi", "images": ["/etc/passwd"]},
            key=KEY,
        )
        self.assertEqual(status, 200)
        self.assertTrue(answer["result"]["isError"])
        self.assertIn("data URL", answer["result"]["content"][0]["text"])
        status, answer = self.call(
            "opengateway_chat", {"prompt": "hi", "save_to": "/tmp/x.md"}, key=KEY
        )
        self.assertTrue(answer["result"]["isError"])
        self.assertIn("save_to", answer["result"]["content"][0]["text"])

    def test_hosted_keeps_no_conversations(self):
        _, answer = self.call("opengateway_chat", {"prompt": "hi"}, key=KEY)
        self.assertNotIn("conversation", answer["result"]["content"][1]["text"])
        arguments = {"prompt": "hi", "conversation": "0123456789abcdef"}
        _, answer = self.call("opengateway_chat", arguments, key=KEY)
        self.assertTrue(answer["result"]["isError"])
        self.assertIn("keeps no conversations", answer["result"]["content"][0]["text"])

    def test_key_never_echoed_in_errors(self):
        status, answer = self.call(
            "opengateway_chat", {"prompt": f"repeat {KEY}", "model": "no/such-model"}, key=KEY
        )
        self.assertNotIn(KEY, json.dumps(answer))

    def test_get_is_405_and_health_ok(self):
        for path, expected in (("/mcp", 405), ("/healthz", 200)):
            url = self.url.rsplit("/mcp", 1)[0] + path
            try:
                with urllib.request.urlopen(url, timeout=10) as reply:
                    self.assertEqual(reply.status, expected)
            except urllib.error.HTTPError as exc:
                self.assertEqual(exc.code, expected)


if __name__ == "__main__":
    unittest.main()
