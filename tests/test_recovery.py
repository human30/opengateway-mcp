"""Recovery at the boundary of the stdio processes and the fake gateway."""

import base64
import json
import os
import threading
import sys
import urllib.error
from unittest import mock

from fake_gateway import KEY, MODELS, MP4, error, png
from stdio_client import ROOT
from test_server import ServerCase

sys.path.insert(0, os.path.join(ROOT, "scripts"))
from opengateway_mcp import api, tools, web
from opengateway_mcp.jobs import JobStore
from opengateway_mcp.mcp_stdio import Call, ToolError

START = "opengateway_start_video"
STATUS = "opengateway_video_status"


class RecoveryTest(ServerCase):
    def test_simultaneous_servers_order_once(self):
        # Both servers have finished preflight when the catalog requests meet.
        ready = threading.Barrier(2, timeout=5)

        def catalog(http, body):
            ready.wait()
            http.send(200, {"data": MODELS})

        self.gateway.next("/models", catalog, catalog)
        clients = [self.client, self.start()]
        args = {"prompt": "moonrise"}
        params = {"name": START, "arguments": args}
        calls = [(c, c.begin("tools/call", params)) for c in clients]
        results = [c.wait(n)["result"] for c, n in calls]
        self.assertEqual(len(self.gateway.posts("/videos")), 1)
        self.assertCountEqual([r["isError"] for r in results], [True, False])
        self.assertIn("job video_1", self.start().refused(START, args))

    def test_history_cache_and_guard_are_per_key_and_origin(self):
        args = {"prompt": "private film"}
        self.client.said(START, args)
        self.gateway.video_polls_left = 0
        self.client.said(STATUS, {"job_id": "video_1"})
        for env in ({"OPENGATEWAY_API_KEY": KEY + "-other"},
                    {"OPENGATEWAY_BASE_URL": self.gateway.url + "/other"}):
            with self.subTest(env=list(env)):
                other = self.start(**env)
                self.assertNotIn("private film", str(other.call(STATUS)))
                other.refused(STATUS, {"job_id": "video_1", "wait_seconds": 0})
                refusal = other.refused(START, args)
                self.assertIn("HTTP", refusal)
        self.assertEqual(len([r for r in self.gateway.requests if r[0] == "POST"]), 3)
        self.assertNotIn("private film", str(self.start(OPENGATEWAY_API_KEY=None).call(STATUS)))
        self.assertIn("job video_1", self.client.refused(START, args))

    def test_uncertain_video_reply_keeps_reservation(self):
        for i, rule in enumerate((
            lambda h, b: h.send(200, {"id": ["not an id"]}),
            lambda h, b: h.send(200, {"id": "v", "error": {"message": "broken"}}),
            lambda h, b: h.send(200, {"id": "v", "status": "failed"}),
            lambda h, b: h.send(200, {"id": KEY}),
            lambda h, b: h.send(307, b"", headers=[("Location", "/v1/videos")]),
            error(529, "upstream_error"),
        )):
            with self.subTest(case=i):
                self.gateway.next("/videos", rule)
                args = {"prompt": "scene " + str(i)}
                self.assertIn("billed", self.client.refused(START, args))
                self.assertIn("billed", self.start().refused(START, args))
        self.assertEqual(len(self.gateway.posts("/videos")), i + 1)

    def test_ambiguous_chat_does_not_fall_back_or_succeed(self):
        finished = {"choices": [{"finish_reason": "stop", "delta": {"content": "half"}}]}
        for rule in (error(500, "unsupported_endpoint"),
                     lambda h, b: h.stream([finished, {"error": {"message": "failed"}}]),
                     lambda h, b: h.stream([])):
            self.gateway.next("/chat/completions", rule)
            self.assertIn("billed", self.client.refused("opengateway_chat", {"prompt": "x"}))
        self.assertEqual(self.gateway.posts("/responses"), [])

    def test_cancel_before_purchase_or_retry(self):
        for path in ("/models", "/videos"):
            with self.subTest(path=path):
                entered, resume = threading.Event(), threading.Event()

                def pause(http, body):
                    entered.set()
                    resume.wait(5)
                    if path == "/models":
                        http.send(200, {"data": MODELS})
                    else:
                        http.fail(429, "concurrency_limit_exceeded", "busy")

                client = self.start()
                self.gateway.next(path, pause)
                args = {"prompt": path}
                number = client.begin("tools/call", {"name": START, "arguments": args})
                self.assertTrue(entered.wait(5))
                client.notify("notifications/cancelled", {"requestId": number})
                client.request("ping")
                resume.set()
                # A second, unrelated call confirms this process is still accepting work.
                client.said("opengateway_credits")
                client.close()
                self.assertEqual(len(self.gateway.posts("/videos")), int(path == "/videos"))

    def test_explicit_take_does_not_reuse_cancelled_order(self):
        entered, resume = threading.Event(), threading.Event()

        def pause(http, body):
            entered.set()
            resume.wait(5)
            http.send(200, {"id": "first", "status": "queued"})

        args = {"prompt": "another take"}
        self.gateway.next("/videos", pause)
        first = self.client.begin("tools/call", {"name": START, "arguments": args})
        self.assertTrue(entered.wait(5))
        self.client.notify("notifications/cancelled", {"requestId": first})
        self.client.request("ping")
        resume.set()
        second = self.client.said(START, dict(args, new_take=True))
        self.assertEqual(second["job_id"], "video_1")
        self.assertEqual(len(self.gateway.posts("/videos")), 2)

    def test_credential_not_persisted_in_metadata_or_text(self):
        self.client.said(START, {"prompt": "echo " + KEY, "model": "model/" + KEY})
        path = os.path.join(self.folder, "echo.md")
        self.client.call("opengateway_chat", {"prompt": KEY, "save_to": path})
        self.client.close()
        for folder, _, names in os.walk(self.folder):
            for name in names:
                self.assertFalse(KEY.encode() in self.read(os.path.join(folder, name)), name)
        self.assertNotIn(KEY, json.dumps(self.client.messages) + "".join(self.client.stderr))

    def test_bad_status_or_non_video_never_overwrites_known_job(self):
        args = {"prompt": "film"}
        self.client.said(START, args)
        lookup = {"job_id": "video_1", "wait_seconds": 0}
        for payload in ({"error": "failure"}, {"id": "other", "status": "failed"},
                        {"status": KEY}, {"status": "completed", "error": "oops"}):
            with self.subTest(case=list(payload)):
                self.gateway.next("/videos/video_1", lambda h, b: h.send(200, payload))
                self.client.refused(STATUS, lookup)
                self.assertEqual(self.client.said(STATUS)["recent_jobs"][0]["status"], "queued")
        self.gateway.video_polls_left = 0
        self.gateway.next("/videos/video_1/content", lambda h, b: h.send(200, {"error": "bad"}))
        self.client.refused(STATUS, lookup)
        self.assertIn("job video_1", self.client.refused(START, args))
        self.assertEqual(self.client.said(STATUS, lookup)["status"], "completed")
        self.assertEqual(len(self.gateway.posts("/videos")), 1)

    def test_invalid_paid_image_or_missing_transcript_is_not_success(self):
        for path, name, args, payload in (
            ("/images/generations", "generate_image", {"prompt": "x"},
             {"data": [{"b64_json": "bm90YW5pbWFnZQ=="}]}),
            ("/audio/transcriptions", "transcribe", {"audio": self.file("audio.mp4", MP4)}, {}),
            ("/decisions", "decide", {"content": "hi", "questions": [
                {"id": "q", "question": "ok?", "type": "yes_no"}]}, {"answers": {}}),
        ):
            with self.subTest(name=name):
                self.gateway.next(path, lambda h, b: h.send(200, payload))
                self.assertIn("billed", self.client.refused("opengateway_" + name, args))
                self.assertEqual(len(self.gateway.posts(path)), 1)

    def test_transport_uncertainty_is_not_a_safe_rejection(self):
        client = api.Api(api.Settings({"OPENGATEWAY_API_KEY": KEY,
                                       "OPENGATEWAY_BASE_URL": self.gateway.url}))
        for reason in (TimeoutError(), ConnectionResetError(), BrokenPipeError()):
            with self.subTest(reason=reason), mock.patch.object(
                web, "_open", side_effect=urllib.error.URLError(reason)
            ) as send:
                with self.assertRaisesRegex(ToolError, "may already have been billed"):
                    client.post_json("/videos", {})
                self.assertEqual(send.call_count, 1)

        for reader in (api.paid_json, lambda r: api.paid_bytes(r, 10)):
            with self.subTest(reader=reader), mock.MagicMock() as reply:
                reply.json.side_effect = reply.read.side_effect = ToolError("answer too large")
                with self.assertRaisesRegex(ToolError, "may already have been billed"):
                    reader(reply)

    def test_lost_local_write_preserves_remote_id_and_guard(self):
        settings = api.Settings({"OPENGATEWAY_API_KEY": KEY, "OPENGATEWAY_BASE_URL": self.gateway.url,
                                 "PLUGIN_DATA": os.path.join(self.folder, "data")})
        box = tools.Toolbox(api.Api(settings))
        args = {"prompt": "already paid"}
        with mock.patch.object(box.jobs, "save", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(ToolError, "video_1.*opengateway_video_status"):
                box.start_video(args, Call())
        self.assertIn("billed", self.client.refused(START, args))
        self.assertEqual(len(self.gateway.posts("/videos")), 1)

    def test_legacy_guard_does_not_disclose_unscoped_order(self):
        fields = {"model": tools.VIDEO_MODEL, "prompt": "old", "seconds": 6, "size": "1344x756"}
        key = tools.fingerprint("video", fields, b"")
        legacy = JobStore(os.path.join(self.folder, "data", "jobs"))
        legacy.save("old_id", key=key, prompt="private", status="queued")
        self.assertNotIn("private", str(self.client.call(STATUS)))
        message = self.client.refused(START, {"prompt": "old"})
        self.assertNotIn("old_id", message)
        self.assertIn("new_take", message)
        self.assertEqual(len(self.gateway.posts("/videos")), 0)
        self.client.said(START, {"prompt": "old", "new_take": True})

    def test_recycled_job_id_must_not_erase_an_earlier_guard(self):
        self.client.said(START, {"prompt": "first job"})
        self.assertIn("billed", self.client.refused(START, {"prompt": "other job"}))
        self.assertIn("job video_1", self.client.refused(START, {"prompt": "first job"}))
        self.assertEqual(len(self.gateway.posts("/videos")), 2)

    def test_video_order_store_is_owner_only_and_rejects_symlinks(self):
        self.client.said(START, {"prompt": "private order"})
        db_files = []
        for folder, _, names in os.walk(os.path.join(self.folder, "data", "jobs")):
            for name in names:
                if name == "orders.sqlite3":
                    db_files.append(os.path.join(folder, name))
        self.assertEqual(len(db_files), 1)
        if os.name != "nt":
            self.assertEqual(os.stat(db_files[0]).st_mode & 0o077, 0)
            target = os.path.join(self.folder, "outside.sqlite3")
            with open(target, "wb") as handle:
                handle.write(b"")
            os.unlink(db_files[0])
            os.symlink(target, db_files[0])
            self.assertIn("Cannot access", self.start().refused(START, {"prompt": "blocked"}))
            self.assertEqual(len(self.gateway.posts("/videos")), 1)

    def test_one_callers_cancellation_does_not_fail_shared_caller_or_next_try(self):
        # (a) First caller cancels while a second live caller shares the same request.
        entered, resume = threading.Event(), threading.Event()

        def busy_first(http, body):
            entered.set()
            resume.wait(5)
            http.fail(429, "concurrency_limit_exceeded", "busy")

        self.gateway.next("/chat/completions", busy_first)
        args = {"prompt": "shared question"}
        params = {"name": "opengateway_chat", "arguments": args}
        first = self.client.begin("tools/call", params)
        self.assertTrue(entered.wait(5))
        second = self.client.begin("tools/call", params)
        self.client.request("ping")
        self.client.notify("notifications/cancelled", {"requestId": first})
        self.client.request("ping")
        resume.set()
        reply = self.client.wait(second)["result"]
        self.assertFalse(reply["isError"], reply)
        self.assertEqual(reply["content"][0]["text"], "You said: shared question")

        # (b) Lone caller cancels during 429 retry: the next identical try must start fresh.
        entered2, resume2 = threading.Event(), threading.Event()

        def busy_lone(http, body):
            entered2.set()
            resume2.wait(5)
            http.fail(429, "concurrency_limit_exceeded", "busy")

        self.gateway.next("/chat/completions", busy_lone)
        lone_args = {"prompt": "lone question"}
        lone = self.client.begin("tools/call", {"name": "opengateway_chat", "arguments": lone_args})
        self.assertTrue(entered2.wait(5))
        self.client.notify("notifications/cancelled", {"requestId": lone})
        self.client.request("ping")
        resume2.set()
        self.client.said("opengateway_credits")
        fresh = self.client.call("opengateway_chat", lone_args)
        self.assertFalse(fresh["isError"], fresh)
        self.assertEqual(fresh["content"][0]["text"], "You said: lone question")

    def test_partial_image_batch_reports_saved_paths(self):
        pic = base64.b64encode(png()).decode()
        # Fewer valid pictures than requested: return saved files with a shortfall warning.
        self.gateway.next(
            "/images/generations",
            lambda h, b: h.send(200, {"data": [{"b64_json": pic}, {"b64_json": pic}]}),
        )
        answer = self.client.said("opengateway_generate_image", {"prompt": "cats", "n": 3})
        self.assertEqual(len(answer["saved_to"]), 2)
        self.assertIn("3", answer.get("warning", ""))
        for path in answer["saved_to"]:
            self.assertTrue(os.path.isfile(path))

        # Bad item before good item, and good-bad-good: keep every valid paid picture.
        for prompt, items, expected in (
            ("bad-then-good", [{"b64_json": "bm90YW5pbWFnZQ=="}, {"b64_json": pic}], 1),
            ("good-bad-good", [{"b64_json": pic}, {"b64_json": "bm90YW5pbWFnZQ=="}, {"b64_json": pic}], 2),
            ("good-http", [{"b64_json": pic}, {"url": "http://example.com/b.png"}], 1),
            ("good-private", [{"b64_json": pic}, {"url": "https://127.0.0.1:9/b.png"}], 1),
        ):
            with self.subTest(case=prompt):
                self.gateway.next("/images/generations", lambda h, b, d=items: h.send(200, {"data": d}))
                out = self.client.said("opengateway_generate_image", {"prompt": prompt, "n": len(items)})
                self.assertEqual(len(out["saved_to"]), expected)
                for path in out["saved_to"]:
                    self.assertTrue(os.path.isfile(path))
                self.assertIn("billed", out.get("warning", ""))

        # Single non-https image URL must still carry the billing warning.
        self.gateway.next(
            "/images/generations",
            lambda h, b: h.send(200, {"data": [{"url": "http://example.com/only.png"}]}),
        )
        refused = self.client.refused("opengateway_generate_image", {"prompt": "single-http"})
        self.assertIn("not https", refused)
        self.assertIn("billed", refused)

        # Disk error on the second picture must still return the first saved picture with a warning.
        settings = api.Settings(
            {
                "OPENGATEWAY_API_KEY": KEY,
                "OPENGATEWAY_BASE_URL": self.gateway.url,
                "PLUGIN_DATA": os.path.join(self.folder, "data"),
            }
        )
        box = tools.Toolbox(api.Api(settings))
        real_save = box.outputs.save
        calls = [0]

        def fail_second(*args, **kwargs):
            calls[0] += 1
            if calls[0] == 2:
                raise OSError("No space left on device")
            return real_save(*args, **kwargs)

        self.gateway.next(
            "/images/generations",
            lambda h, b: h.send(200, {"data": [{"b64_json": pic}, {"b64_json": pic}]}),
        )
        with mock.patch.object(box.outputs, "save", side_effect=fail_second):
            content = box.generate_image({"prompt": "enospc", "n": 2}, Call())
        parsed = json.loads(content[0]["text"])
        self.assertEqual(len(parsed["saved_to"]), 1)
        self.assertTrue(os.path.isfile(parsed["saved_to"][0]))
        self.assertIn("billed", parsed.get("warning", ""))
