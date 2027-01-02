"""End to end: the real server process, talked to over stdio, with a fake OpenGateway."""

from __future__ import annotations

import base64
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest

from fake_gateway import KEY, MP3, MP4, WAV, Gateway, error, hang_up, png, slow
from stdio_client import MODERN, ROOT, Client

sys.path.insert(0, os.path.join(ROOT, "scripts"))
from opengateway_mcp import mcp_stdio

FREE = {
    "opengateway_credits",
    "opengateway_models",
    "opengateway_generation_cost",
    "opengateway_video_status",
}


class ServerCase(unittest.TestCase):
    def setUp(self):
        self.folder = os.path.realpath(tempfile.mkdtemp(prefix="og-mcp-"))
        self.addCleanup(shutil.rmtree, self.folder, True)
        self.gateway = Gateway()
        self.addCleanup(self.gateway.close)
        self.client = self.start()

    def start(self, **env):
        settings = {
            "OPENGATEWAY_API_KEY": KEY,
            "OPENGATEWAY_BASE_URL": self.gateway.url,
            "PLUGIN_DATA": os.path.join(self.folder, "data"),
        }
        settings.update(env)
        client = Client({k: v for k, v in settings.items() if v is not None})
        self.addCleanup(client.close)
        return client

    def file(self, name, raw):
        path = os.path.join(self.folder, name)
        with open(path, "wb") as handle:
            handle.write(raw)
        return path

    def read(self, path):
        with open(path, "rb") as handle:
            return handle.read()


class ProtocolTest(ServerCase):
    def test_legacy_handshake(self):
        for asked, given in (("2025-06-18", "2025-06-18"), ("1999-01-01", "2025-11-25")):
            result = self.client.request("initialize", {"protocolVersion": asked})["result"]
            self.assertEqual(result["protocolVersion"], given)
            self.assertEqual(result["serverInfo"]["name"], "opengateway")
        self.client.notify("notifications/initialized", {})
        self.assertEqual(self.client.request("ping")["result"], {})
        tools = self.client.request("tools/list")["result"]
        self.assertNotIn("resultType", tools)
        self.assertEqual(len(tools["tools"]), 12)

    def test_stateless_protocol(self):
        found = self.client.request("server/discover", {"_meta": MODERN})["result"]
        self.assertEqual(found["supportedVersions"], ["2026-07-28"])
        self.assertEqual(found["resultType"], "complete")
        self.assertIn("io.modelcontextprotocol/serverInfo", found["_meta"])
        listing = self.client.request("tools/list", {"_meta": MODERN})["result"]
        self.assertEqual((listing["resultType"], listing["cacheScope"]), ("complete", "public"))
        call = {"name": "opengateway_credits", "arguments": {}, "_meta": MODERN}
        answer = self.client.request("tools/call", call)["result"]
        self.assertEqual((answer["resultType"], answer["isError"]), ("complete", False))
        self.assertEqual(self.client.request("ping", {"_meta": MODERN})["error"]["code"], -32601)

    def test_unknown_future_version(self):
        meta = dict(MODERN, **{"io.modelcontextprotocol/protocolVersion": "2099-01-01"})
        problem = self.client.request("tools/list", {"_meta": meta})["error"]
        self.assertEqual(problem["code"], -32022)
        self.assertEqual(problem["data"]["supported"], ["2026-07-28"])

    def test_bad_messages_do_not_stop_it(self):
        self.client.process.stdin.write(b"not json\n[]\n\n{}\n\xff\xfe\n")
        self.client.write([{"jsonrpc": "2.0", "id": "a", "method": "ping"}, 7])
        batch = self.client.find(lambda m: isinstance(m, list))
        self.assertEqual(
            batch,
            [
                {"jsonrpc": "2.0", "id": "a", "result": {}},
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32600, "message": "Not a JSON-RPC request"},
                },
            ],
        )
        self.assertEqual(self.client.request("nope")["error"]["code"], -32601)
        unknown = self.client.request("tools/call", {"name": "nope"})
        self.assertEqual(unknown["error"]["code"], -32602)

    def test_mixed_batches_and_non_object_params(self):
        # Mixed batch: valid request, notification, client response, invalid item -> single array
        # containing only the two items that expect an answer.
        self.client.write(
            [
                {"jsonrpc": "2.0", "id": "b1", "method": "ping"},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": "resp-ignore", "result": {}},
                "not-a-request",
            ]
        )
        mixed = self.client.find(
            lambda m: isinstance(m, list) and any(x.get("id") == "b1" for x in m)
        )
        self.assertEqual(
            mixed,
            [
                {"jsonrpc": "2.0", "id": "b1", "result": {}},
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32600, "message": "Not a JSON-RPC request"},
                },
            ],
        )
        # All-invalid batch still emits a single JSON array of -32600 errors.
        self.client.write([1, {}])
        invalid_batch = self.client.find(
            lambda m: isinstance(m, list)
            and len(m) == 2
            and all(x.get("id") is None and x["error"]["code"] == -32600 for x in m)
        )
        self.assertEqual(len(invalid_batch), 2)
        # All-notification batch emits nothing.
        before = len(self.client.messages)
        self.client.write([{"jsonrpc": "2.0", "method": "notifications/initialized"}])
        # Non-object params on requests with "id" get -32602; None and [] are accepted.
        for params in (["x"], "x", 7, True, 0, ""):
            for method in ("tools/call", "tools/list", "ping"):
                with self.subTest(method=method, params=params):
                    reply = self.client.request(method, params)
                    self.assertEqual(reply["error"]["code"], -32602)
                    self.assertEqual(reply["error"]["message"], "params must be an object")
        # Notifications with non-object params are silently ignored.
        self.client.notify("notifications/cancelled", ["not-a-dict"])
        self.client.notify("tools/call", ["x"])
        for params in (None, []):
            self.assertEqual(len(self.client.request("tools/list", params)["result"]["tools"]), 12)
        self.assertGreater(len(self.client.messages), before)

    def test_cancelled_queued_call_never_runs_handler(self):
        # Fill all parallel slots, queue two calls, cancel both while queued, then release slots.
        entered = threading.Barrier(mcp_stdio._MAX_PARALLEL_CALLS + 1, timeout=5)
        release = threading.Event()
        queued_ran = []

        def slow_handler(args, call):
            entered.wait(timeout=5)
            release.wait(timeout=5)
            return "ok"

        def queued_handler(args, call):
            queued_ran.append(args)
            return "should-not-run"

        slow_tool = mcp_stdio.Tool("slow", "Slow", "Slow", {}, slow_handler)
        queued_tool = mcp_stdio.Tool(
            "queued",
            "Queued",
            "Queued",
            {"required_field": {"type": "string"}},
            queued_handler,
            required=("required_field",),
        )
        server = mcp_stdio.Server("test", "Test", "0.0.0", "", [slow_tool, queued_tool])
        server._out = io.BytesIO()
        answers = []
        done = threading.Condition()

        def record(value):
            with done:
                answers.append(value)
                done.notify_all()

        for i in range(mcp_stdio._MAX_PARALLEL_CALLS):
            server._dispatch(
                {"jsonrpc": "2.0", "id": f"s{i}", "method": "tools/call", "params": {"name": "slow"}},
                record,
            )
        entered.wait(timeout=5)

        # Queue one valid call and one with missing required args; cancel both before a slot opens.
        server._dispatch(
            {
                "jsonrpc": "2.0",
                "id": "q-valid",
                "method": "tools/call",
                "params": {"name": "queued", "arguments": {"required_field": "x"}},
            },
            record,
        )
        server._dispatch(
            {
                "jsonrpc": "2.0",
                "id": "q-bad-args",
                "method": "tools/call",
                "params": {"name": "queued", "arguments": {}},
            },
            record,
        )
        server._dispatch(
            {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": "q-valid"}},
            lambda _: None,
        )
        server._dispatch(
            {
                "jsonrpc": "2.0",
                "method": "notifications/cancelled",
                "params": {"requestId": "q-bad-args"},
            },
            lambda _: None,
        )
        release.set()

        expected_total = mcp_stdio._MAX_PARALLEL_CALLS + 2
        with done:
            self.assertTrue(
                done.wait_for(lambda: len(answers) == expected_total, timeout=5),
                f"Only got {len(answers)} answers",
            )
        self.assertEqual(queued_ran, [])
        non_null = [a for a in answers if a is not None]
        self.assertEqual(len(non_null), mcp_stdio._MAX_PARALLEL_CALLS)
        self.assertEqual(
            {a["id"] for a in non_null}, {f"s{i}" for i in range(mcp_stdio._MAX_PARALLEL_CALLS)}
        )

    def test_tool_list_is_complete_and_says_what_costs(self):
        listing = self.client.request("tools/list")["result"]["tools"]
        self.assertEqual(listing, self.client.request("tools/list")["result"]["tools"])
        for tool in listing:
            with self.subTest(tool["name"]):
                self.assertRegex(tool["name"], r"^opengateway_[a-z_]+$")
                marker = "FREE" if tool["name"] in FREE else "BILLED"
                self.assertIn(marker, tool["description"])
                self.assertEqual(tool["inputSchema"]["type"], "object")
                self.check_schema(tool["inputSchema"])

    def check_schema(self, schema):
        """Only the plain JSON Schema that every model provider accepts."""
        self.assertIsInstance(schema.get("type"), str)
        self.assertFalse({"oneOf", "anyOf", "allOf", "$ref", "$defs"} & set(schema))
        for child in schema.get("properties", {}).values():
            self.check_schema(child)
        if schema["type"] == "array":
            self.check_schema(schema["items"])

    def test_wrong_arguments_are_explained(self):
        for arguments, expected in (
            ({}, "Missing argument(s) in arguments: prompt"),
            ({"prompt": "x", "size_": "1"}, "Unknown argument(s)"),
            ({"prompt": "x", "seconds": 60}, "at most 15"),
            ({"prompt": "x", "resolution": "8K"}, "must be one of"),
            ({"prompt": ["x"]}, "must be of type string"),
        ):
            self.assertIn(expected, self.client.refused("opengateway_start_video", arguments))
        self.assertEqual(self.gateway.posts("/videos"), [])
        # Slips that are harmless are taken as meant.
        self.client.said("opengateway_start_video", {"prompt": "x", "seconds": "8", "image": None})
        self.assertEqual(json.loads(self.gateway.posts("/videos")[0][3])["seconds"], 8)
        for texts in ("one", '["one"]'):
            self.assertEqual(self.client.said("opengateway_embed", {"texts": texts})["count"], 1)

    def test_progress_and_end_of_input(self):
        self.gateway.next(
            "/audio/transcriptions", slow(11, lambda h, b: h.send(200, {"text": "a"}))
        )
        path = self.file("a.wav", WAV)
        params = {"name": "opengateway_transcribe", "arguments": {"audio": path}}
        self.client.begin("tools/call", dict(params, _meta={"progressToken": "t"}))
        beat = self.client.find(
            lambda m: isinstance(m, dict) and m.get("method") == "notifications/progress"
        )
        self.assertEqual(beat["params"]["progressToken"], "t")
        started = time.monotonic()
        self.assertEqual(self.client.close(), 0)
        self.assertLess(time.monotonic() - started, 12)


class ToolsTest(ServerCase):
    def test_chat(self):
        result = self.client.call("opengateway_chat", {"prompt": "안녕", "system": "be kind"})
        self.assertEqual(result["content"][0]["text"], "You said: 안녕")
        details = json.loads(result["content"][1]["text"])
        self.assertEqual(details["cost_usd"], 0.0001)
        self.assertEqual((details["id"], details["finish"]), ("chatcmpl-1", "stop"))
        body = json.loads(self.gateway.posts("/chat/completions")[0][3])
        self.assertEqual(body["model"], "deepseek/deepseek-v4.1-flash-eco")
        self.assertEqual(body["messages"][0], {"role": "system", "content": "be kind"})

    def test_chat_uses_the_endpoint_the_model_has(self):
        arguments = {"prompt": "hi", "model": "openai/gpt-6-sol", "images": [self.file("p", png())]}
        result = self.client.call("opengateway_chat", arguments)
        self.assertEqual(result["content"][0]["text"], "Hello from responses")
        body = json.loads(self.gateway.posts("/responses")[0][3])
        parts = body["input"][0]["content"]
        self.assertEqual([part["type"] for part in parts], ["input_image", "input_text"])
        self.assertTrue(parts[0]["image_url"].startswith("data:image/png;base64,"))
        self.assertEqual(self.gateway.posts("/chat/completions"), [])

    def test_long_chat_answer_goes_to_a_file(self):
        words = "long words " * 5000
        chunk = {"id": "c", "choices": [{"delta": {"content": words}, "finish_reason": "stop"}]}
        self.gateway.next("/chat/completions", lambda h, b: h.stream([chunk]))
        result = self.client.call("opengateway_chat", {"prompt": "write"})
        self.assertLess(len(json.dumps(result)), 6000)
        saved = json.loads(result["content"][1]["text"])["saved_to"]
        self.assertEqual(self.read(saved).decode(), words)

    def test_broken_stream_is_not_asked_again(self):
        chunk = {"id": "gen-7", "choices": [{"delta": {"content": "half an ans"}}]}
        self.gateway.next("/chat/completions", lambda h, b: h.stream([chunk], done=False))
        said = self.client.refused("opengateway_chat", {"prompt": "x"})
        for part in ("broke off", "half an ans", "gen-7", "billed"):
            self.assertIn(part, said)
        self.assertEqual(len(self.gateway.posts("/chat/completions")), 1)

    def test_speech(self):
        said = self.client.said("opengateway_text_to_speech", {"text": "안녕하세요"})
        self.assertEqual(self.read(said["saved_to"]), MP3)
        self.assertTrue(said["saved_to"].endswith(".mp3"))
        body = json.loads(self.gateway.posts("/audio/speech")[0][3])
        self.assertEqual((body["voice"], body["language"]), ("sohee", "Auto"))
        target = os.path.join(self.folder, "work", "목소리.wav")
        said = self.client.said("opengateway_text_to_speech", {"text": "Hi", "save_to": target})
        self.assertEqual((said["saved_to"], self.read(target)), (target, WAV))
        self.assertEqual(json.loads(self.gateway.posts("/audio/speech")[1][3])["voice"], "ryan")

    def test_transcribe(self):
        path = self.file("회의 녹음.wav", WAV)
        said = self.client.said("opengateway_transcribe", {"audio": path, "language": "ko"})
        self.assertEqual(said["text"], "안녕하세요")
        body = self.gateway.posts("/audio/transcriptions")[0][3]
        self.assertIn(WAV, body)
        self.assertIn('name="language"\r\n\r\nko'.encode(), body)

    def test_images(self):
        arguments = {"prompt": "a cat", "n": 2, "save_to": self.folder, "preview": True}
        result = self.client.call("opengateway_generate_image", arguments)
        said = json.loads(result["content"][0]["text"])
        self.assertEqual(len(set(said["saved_to"])), 2)
        for path in said["saved_to"]:
            self.assertEqual((os.path.dirname(path), self.read(path)), (self.folder, png()))
        self.assertEqual(result["content"][1]["type"], "image")
        self.assertEqual(base64.b64decode(result["content"][1]["data"]), png())
        plain = self.client.call("opengateway_generate_image", {"prompt": "a dog"})
        self.assertEqual([item["type"] for item in plain["content"]], ["text"])

    def test_edit_image(self):
        images = [self.file("a.png", png()), self.file("b.png", png(3, 3))]
        said = self.client.said("opengateway_edit_image", {"images": images, "prompt": "merge"})
        self.assertTrue(os.path.isfile(said["saved_to"][0]))
        body = self.gateway.posts("/images/edits")[0][3]
        self.assertEqual(body.count(b'name="image"; filename='), 2)

    def test_video_from_order_to_file(self):
        order = self.client.said("opengateway_start_video", {"prompt": "waves", "seconds": 5})
        self.assertEqual((order["job_id"], order["estimated_cost_usd"]), ("video_1", 0.4))
        early = {"job_id": "video_1", "wait_seconds": 0}
        self.assertEqual(
            self.client.said("opengateway_video_status", early)["status"], "in_progress"
        )
        done = self.client.said("opengateway_video_status", {"job_id": "video_1"})
        self.assertEqual(self.read(done["saved_to"]), MP4)
        # The file server is another host in real life, so it must not see the key.
        fetched = self.gateway.gets("/files/video_1.mp4")
        self.assertEqual(len(fetched), 1)
        self.assertNotIn("Authorization", fetched[0][2])
        again = self.client.said("opengateway_video_status", {"job_id": "video_1"})
        self.assertEqual(again["saved_to"], done["saved_to"])
        self.assertEqual(len(self.gateway.gets("/files/video_1.mp4")), 1)
        copy = {"job_id": "video_1", "save_to": os.path.join(self.folder, "copy.mp4")}
        self.assertEqual(
            self.read(self.client.said("opengateway_video_status", copy)["saved_to"]), MP4
        )
        listed = self.client.said("opengateway_video_status")["recent_jobs"]
        self.assertEqual([job["job_id"] for job in listed], ["video_1"])

    def test_video_from_picture(self):
        arguments = {"prompt": "zoom", "image": self.file("a.png", png()), "resolution": "480p"}
        self.client.said("opengateway_start_video", arguments)
        body = self.gateway.posts("/videos")[0][3]
        self.assertIn(b'name="input_reference"; filename="a.png"', body)
        self.assertIn(b"832x468", body)

    def test_decide(self):
        questions = [
            {"id": "refund", "type": "yes_no", "question": "A refund?", "yes_means": "money back"},
            {
                "id": "team",
                "type": "choice",
                "question": "Who?",
                "options": [{"name": "a"}, {"name": "b"}],
            },
            {"id": "mood", "type": "score", "question": "Angry?", "levels": ["no", "yes"]},
        ]  # fmt: skip
        arguments = {"content": '{"ticket": "charged twice"}', "questions": questions}
        said = self.client.said("opengateway_decide", arguments)
        self.assertEqual(said["answers"]["refund"], {"type": "yes_no", "probability_of_yes": 0.9})
        body = json.loads(self.gateway.posts("/decisions")[0][3])
        self.assertEqual(body["state"], {"ticket": "charged twice"})
        self.assertEqual(body["questions"]["team"]["criteria"], {"a": None, "b": None})
        self.assertEqual(body["model"], "sionic-ai/decider-4b")
        arguments["images"] = [self.file("a.png", png())]
        self.client.said("opengateway_decide", arguments)
        body = json.loads(self.gateway.posts("/decisions")[1][3])
        self.assertEqual(body["model"], "sionic-ai/jev-omni")
        questions[1]["options"].pop()
        self.assertIn("two or more", self.client.refused("opengateway_decide", arguments))

    def test_embed_and_rank(self):
        said = self.client.said("opengateway_embed", {"texts": ["a", "bb"] * 100})
        self.assertEqual((said["count"], said["dimensions"]), (200, 2))
        bodies = [json.loads(req[3]) for req in self.gateway.posts("/embeddings")]
        self.assertEqual(len(bodies), 2)
        for body in bodies:
            self.assertNotIn("input_type", body)
            self.assertEqual(body["extra"], {"input_type": "document"})
        saved = json.loads(self.read(said["saved_to"]))
        self.assertEqual([row["embedding"][0] for row in saved["data"][:2]], [1.0, 2.0])
        self.client.said(
            "opengateway_embed", {"texts": ["q"], "input_type": "query", "dimensions": 64}
        )
        query_body = json.loads(self.gateway.posts("/embeddings")[-1][3])
        self.assertNotIn("input_type", query_body)
        self.assertEqual(query_body["extra"], {"input_type": "query"})
        self.assertEqual(query_body["dimensions"], 64)
        arguments = {"query": "aaaa", "documents": ["a", "bbbb", "cc"]}
        said = self.client.said("opengateway_embed", arguments)
        self.assertEqual([row["index"] for row in said["ranking"]], [1, 2, 0])
        self.assertNotIn("saved_to", said)
        rank_bodies = [json.loads(req[3]) for req in self.gateway.posts("/embeddings")[-2:]]
        for body in rank_bodies:
            self.assertNotIn("input_type", body)
        self.assertEqual(
            [body["extra"] for body in rank_bodies],
            [{"input_type": "query"}, {"input_type": "document"}],
        )

    def test_free_look_ups(self):
        self.assertEqual(self.client.said("opengateway_credits")["balance"], 12.34)
        arguments = {"generation_id": "chatcmpl-1"}
        cost = self.client.said("opengateway_generation_cost", arguments)
        self.assertEqual(cost["total_cost"], 0.000123)
        listing = self.client.call("opengateway_models")["content"][0]["text"]
        self.assertIn("6 models this key may use", listing)
        self.assertIn("$0.1 in, $0.5 out per 1M tokens", listing)
        self.assertIn("$0.08 per second at 768P", listing)
        self.assertIn("$0.010 per image", listing)
        self.assertNotIn("old/retired", listing)
        chat = self.client.call("opengateway_models", {"use_for": "chat"})["content"][0]["text"]
        self.assertIn("4 models", chat)


class MoneyTest(ServerCase):
    """One failed or repeated request never quietly pays twice."""

    def test_turned_away_requests_are_tried_again(self):
        self.gateway.next(
            "/images/generations",
            error(429, "concurrency_limit_exceeded"),
            error(529, "overloaded"),
        )
        self.client.said("opengateway_generate_image", {"prompt": "x"})
        self.assertEqual(len(self.gateway.posts("/images/generations")), 3)

    def test_doubtful_failures_are_not_tried_again(self):
        for name, path, arguments in (
            ("opengateway_generate_image", "/images/generations", {"prompt": "x"}),
            ("opengateway_text_to_speech", "/audio/speech", {"text": "x"}),
            ("opengateway_chat", "/chat/completions", {"prompt": "x"}),
            ("opengateway_start_video", "/videos", {"prompt": "x"}),
            ("opengateway_embed", "/embeddings", {"texts": ["x"]}),
        ):
            for number, rule in enumerate((error(500, ""), error(504, ""), hang_up), 1):
                with self.subTest(name, number=number):
                    self.gateway.next(path, rule)
                    said = self.client.refused(
                        name,
                        dict(arguments, **{"new_take": True}) if "video" in name else arguments,
                    )
                    self.assertIn("may already have been billed", said)
                    self.assertEqual(len(self.gateway.posts(path)), number)

    def test_plain_refusals_say_why(self):
        self.gateway.next("/audio/speech", error(402, "insufficient_balance", "No balance"))
        said = self.client.refused("opengateway_text_to_speech", {"text": "x"})
        self.assertIn("balance is used up", said)
        self.assertNotIn("already have been billed", said)

    def test_same_video_is_not_ordered_twice(self):
        arguments = {"prompt": "waves"}
        self.client.said("opengateway_start_video", arguments)
        self.assertIn("job video_1", self.client.refused("opengateway_start_video", arguments))
        self.client.close()
        restarted = self.start()
        self.assertIn("job video_1", restarted.refused("opengateway_start_video", arguments))
        self.assertEqual(len(self.gateway.posts("/videos")), 1)
        restarted.said("opengateway_start_video", dict(arguments, new_take=True))
        self.assertEqual(len(self.gateway.posts("/videos")), 2)

    def test_unanswered_video_order_is_remembered(self):
        self.gateway.next("/videos", hang_up)
        self.assertIn(
            "may already", self.client.refused("opengateway_start_video", {"prompt": "x"})
        )
        said = self.client.refused("opengateway_start_video", {"prompt": "x"})
        self.assertIn("may have been billed", said)
        self.assertEqual(len(self.gateway.posts("/videos")), 1)
        self.gateway.next("/videos", error(400, "bad"))
        self.client.refused("opengateway_start_video", {"prompt": "y"})
        self.client.said("opengateway_start_video", {"prompt": "y"})

    def test_client_that_gives_up_gets_the_paid_result_later(self):
        arguments = {"prompt": "slow cat"}
        real = lambda h, b: self.gateway.answer(h, "/images/generations", b)
        self.gateway.next("/images/generations", slow(1.5, real))
        params = {"name": "opengateway_generate_image", "arguments": arguments}
        first = self.client.begin("tools/call", params)
        time.sleep(0.5)
        self.client.notify("notifications/cancelled", {"requestId": first})
        time.sleep(0.3)
        said = self.client.said("opengateway_generate_image", arguments)  # Joins the running one.
        self.assertIn("not billed again", said["note"])
        self.assertEqual(len(self.gateway.posts("/images/generations")), 1)
        self.assertFalse([m for m in self.client.messages if m.get("id") == first])
        self.client.said("opengateway_generate_image", arguments)  # A new wish is a new picture.
        self.assertEqual(len(self.gateway.posts("/images/generations")), 2)

    def test_same_request_twice_at_once_is_one_purchase(self):
        real = lambda h, b: self.gateway.answer(h, "/audio/speech", b)
        self.gateway.next("/audio/speech", slow(1, real))
        params = {"name": "opengateway_text_to_speech", "arguments": {"text": "one"}}
        numbers = [self.client.begin("tools/call", params) for _ in range(2)]
        for number in numbers:
            self.assertFalse(self.client.wait(number)["result"]["isError"])
        self.assertEqual(len(self.gateway.posts("/audio/speech")), 1)

    def test_paid_embedding_batches_survive_a_later_failure(self):
        texts = [f"text {i}" for i in range(200)]
        real = lambda h, b: self.gateway.answer(h, "/embeddings", b)
        self.gateway.next("/embeddings", real, error(500, ""))
        self.client.refused("opengateway_embed", {"texts": texts})
        self.client.said("opengateway_embed", {"texts": texts})
        sizes = [len(json.loads(r[3])["input"]) for r in self.gateway.posts("/embeddings")]
        self.assertEqual(sizes, [128, 72, 72])

    def test_a_paid_query_survives_a_failure_of_the_documents(self):
        documents = [f"text {i}" for i in range(200)]
        arguments = {"query": "which?", "documents": documents}
        real = lambda h, b: self.gateway.answer(h, "/embeddings", b)
        self.gateway.next("/embeddings", real, error(500, ""), real, error(500, ""))
        self.client.refused("opengateway_embed", arguments)  # The query and no documents.
        self.client.refused("opengateway_embed", arguments)  # 128 of the documents.
        said = self.client.said("opengateway_embed", arguments)
        self.assertEqual((said["count"], said["usage"]), (200, {"prompt_tokens": 201}))
        sizes = [len(json.loads(r[3])["input"]) for r in self.gateway.posts("/embeddings")]
        self.assertEqual(sizes, [1, 128, 128, 72, 72])
        self.client.said("opengateway_embed", arguments)  # A new wish, and nothing is left.
        sizes = [len(json.loads(r[3])["input"]) for r in self.gateway.posts("/embeddings")]
        self.assertEqual(sizes[5:], [1, 128, 72])

    def test_failed_download_does_not_lose_the_video(self):
        self.client.said("opengateway_start_video", {"prompt": "x"})
        self.gateway.video_polls_left = 0
        self.gateway.next("/videos/video_1/content", *[error(503, "") for _ in range(3)])
        arguments = {"job_id": "video_1"}
        self.assertIn("Nothing is lost", self.client.refused("opengateway_video_status", arguments))
        done = self.client.said("opengateway_video_status", arguments)
        self.assertEqual(self.read(done["saved_to"]), MP4)

    def test_nothing_is_sent_when_the_result_could_not_be_saved(self):
        for target in ("/etc/x.png", "relative.png", os.path.join(self.folder, ".ssh", "a.png")):
            self.client.refused("opengateway_generate_image", {"prompt": "x", "save_to": target})
        self.assertEqual(self.gateway.posts("/images/generations"), [])


class SafetyTest(ServerCase):
    def test_only_real_media_leaves_the_computer(self):
        secrets = {
            "id_ed25519": b"-----BEGIN OPENSSH PRIVATE KEY-----\nabc\n",
            "photo.png": b"OPENAI_API_KEY=sk-secret\n",
            "voice.mp3": "비밀".encode("utf-16"),
            "store.jpg": b"SQLite format 3\x00" + b"\x00" * 90,
        }
        for name, raw in secrets.items():
            path = self.file(name, raw)
            for tool, arguments in (
                ("opengateway_edit_image", {"images": [path], "prompt": "x"}),
                ("opengateway_transcribe", {"audio": path}),
                ("opengateway_start_video", {"image": path, "prompt": "x"}),
                ("opengateway_chat", {"images": [path], "prompt": "x"}),
            ):
                with self.subTest(name, tool=tool):
                    self.assertIn("not a supported", self.client.refused(tool, arguments))
        web = {"images": ["http://169.254.169.254/latest"], "prompt": "x"}
        self.assertIn("Web addresses", self.client.refused("opengateway_edit_image", web))
        self.assertFalse([r for r in self.gateway.requests if r[0] == "POST"])

    def test_existing_files_stay_as_they_are(self):
        path = self.file("mine.png", b"precious")
        arguments = {"prompt": "x", "save_to": path}
        said = self.client.said("opengateway_generate_image", arguments)
        self.assertEqual(self.read(path), b"precious")
        self.assertEqual(said["saved_to"], [os.path.join(self.folder, "mine-2.png")])

    def test_key_never_shows(self):
        leak = lambda h, b: h.fail(400, "bad", f"You sent Bearer {KEY}")
        self.gateway.next("/audio/speech", leak)
        said = self.client.refused("opengateway_text_to_speech", {"text": "x"})
        self.assertIn("[API key]", said)
        self.client.said("opengateway_start_video", {"prompt": "x"})
        self.client.close()
        everything = json.dumps(self.client.messages) + "".join(self.client.stderr)
        for folder, _, names in os.walk(self.folder):
            for name in names:
                everything += self.read(os.path.join(folder, name)).decode("utf-8", "replace")
        self.assertNotIn(KEY, everything)

    def test_without_a_key(self):
        for key in (None, "${OPENGATEWAY_API_KEY}"):
            client = self.start(OPENGATEWAY_API_KEY=key)
            self.assertIn(
                "Plugins > Installed", client.refused("opengateway_chat", {"prompt": "x"})
            )
            self.assertIn("models", client.call("opengateway_models")["content"][0]["text"])
        self.assertEqual(self.gateway.posts("/chat/completions"), [])

    def test_key_is_not_sent_in_the_clear(self):
        client = self.start(OPENGATEWAY_BASE_URL="http://example.com/v1")
        self.assertIn("https://", client.refused("opengateway_credits"))

    def test_results_are_not_fetched_from_private_networks(self):
        image = {"data": [{"url": "https://127.0.0.1:9/a.png"}]}
        self.gateway.next("/images/generations", lambda h, b: h.send(200, image))
        said = self.client.refused("opengateway_generate_image", {"prompt": "x"})
        self.assertIn("private network", said)


if __name__ == "__main__":
    unittest.main()
