"""The tools an agent sees. Each one checks everything it can before it spends anything."""

from __future__ import annotations

import base64
import binascii
import json
import math
import os
import re
import shutil
import threading
import time
from collections.abc import Iterator
from typing import Any, Optional
from urllib.parse import quote, urljoin

from .api import (
    Api,
    HttpFailure,
    NotBilled,
    Unanswered,
    get_settled,
    paid_bytes,
    paid_json,
    price_text,
    read_error,
)
from .files import Outputs, data_url, extension, load_media, sniff, stamp
from .mcp_stdio import Call, ToolError, text
from .once import PaidCalls, fingerprint
from .schemas import (
    DECIDE_IMAGE_MODEL,
    DECIDE_TEXT_MODEL,
    EMBED_MODEL,
    ENDPOINTS,
    STT_MODEL,
    TTS_MODEL,
    VIDEO_MODEL,
    VIDEO_SIZES,
    build as build,
)
from .video_orders import VIDEO_OVER, VideoOrders
from .web import (
    REDIRECTS,
    NoAnswer,
    NotSent,
    Reply,
    download,
    multipart,
    save_stream,
    send,
)

MIB = 1024 * 1024
INLINE_CHARS = 30_000  # Longer answers go to a file, so they don't flood the conversation.
HEAD_CHARS = 4_000
PREVIEW_BYTES = 1 * MIB
MAX_IMAGE = 20 * MIB
MAX_IMAGES_TOTAL = 32 * MIB
MAX_AUDIO = 100 * MIB
MAX_VIDEO = 1024 * MIB

IMAGE_SIZES = {"landscape": "1536x1024", "square": "1024x1024", "portrait": "1024x1536"}
VIDEO_ACTIVE = ("queued", "pending", "in_progress", "processing", "running")
VIDEO_DONE = ("completed", "succeeded")
EMBED_BATCH = 128
REUSED = "This is the answer to the same request made a moment ago; it was not billed again."


def _required_text(args: dict[str, Any], name: str) -> str:
    value = str(args.get(name) or "")
    if not value.strip():
        raise ToolError(f"{name} must not be empty.")
    return value


class Toolbox:
    def __init__(self, api: Api):
        self.api = api
        self.outputs = Outputs(api.settings.output_dir)
        scope = fingerprint(api.settings.base_url, api.settings.key)
        self.jobs = VideoOrders(os.path.join(api.settings.data_dir, "jobs", scope))
        self.paid = PaidCalls()
        self._embedded: dict[str, tuple[list[list[float]], dict[str, Any]]] = {}

    @property
    def hosted(self) -> bool:
        return bool(getattr(self.api.settings, "hosted", False))

    def _guard_hosted(self, args: dict[str, Any], *ref_groups: Any) -> None:
        """Hosted mode: no server-side file paths in or out, data URLs only."""
        if not self.hosted:
            return
        if args.get("save_to"):
            raise ToolError(
                "save_to is not available on the hosted server; results come back inline."
            )
        for group in ref_groups:
            refs = group if isinstance(group, list) else [group]
            for ref in refs:
                if ref and not str(ref).strip().lower().startswith("data:"):
                    raise ToolError(
                        "On the hosted server, pass media as a base64 data URL; "
                        "server file paths are not read."
                    )

    # -- chat --------------------------------------------------------------------------

    def chat(self, args: dict[str, Any], call: Call) -> Any:
        prompt = _required_text(args, "prompt")
        self._guard_hosted(args, args.get("images") or [])
        model = args.get("model") or self.api.settings.chat_model
        images = self._data_urls(args.get("images") or [])
        self.api.headers()  # Stops here when there is no key.
        plan = self.outputs.plan(args.get("save_to"), stamp("chat")) if "save_to" in args else None
        endpoints = self.api.find_model(model).get("endpoints") or ["chat_completions"]
        use_responses = "chat_completions" not in endpoints and "responses" in endpoints
        key = fingerprint("chat", args, images)

        def work(stop: threading.Event) -> dict[str, Any]:
            path, body = _chat_request(args, model, prompt, images, use_responses)
            try:
                reply = self.api.post_json(path, body, stop)
            except HttpFailure as exc:
                if (
                    exc.status not in (400, 404, 422)
                    or exc.code != "unsupported_endpoint"
                    or use_responses
                ):
                    raise
                path, body = _chat_request(args, model, prompt, images, True)
                reply = self.api.post_json(path, body, stop)
            result = _read_chat(reply)
            answer = self.api.settings.redact(result.pop("text"))
            if self.hosted:
                if len(answer) > 1_000_000:
                    result["note"] = f"{len(answer)} characters; truncated at 1000000 here."
                    answer = answer[:1_000_000]
                return {"text": answer, "details": result}
            if plan or len(answer) > INLINE_CHARS:
                target = plan or self.outputs.plan(None, stamp("chat"))
                ext = target[2] if target[2] in ("md", "txt", "json") else "md"
                result["saved_to"] = self.outputs.save(target, answer.encode("utf-8"), ext)
            if len(answer) > INLINE_CHARS:
                result["note"] = f"{len(answer)} characters; only the start is shown here."
                answer = answer[:HEAD_CHARS]
            return {"text": answer, "details": result}

        call.stage = self.api.settings.redact(f"waiting for {model}")
        done, reused = self.paid.run(key, work, call)
        details = dict(done["details"], note=REUSED) if reused else done["details"]
        return [text(done["text"] or "(The model returned no text.)"), text(details)]

    def _data_urls(self, refs: list[str]) -> list[str]:
        """Images as data URLs, within OpenGateway's limits for one request."""
        total, urls = 0, []
        for ref in refs:
            raw, _, mime = load_media(ref, ("image/",), MAX_IMAGE)
            total += len(raw)
            if total > MAX_IMAGES_TOTAL:
                raise ToolError("All images together may be at most 32 MiB.")
            urls.append(data_url(raw, mime))
        return urls

    # -- speech ------------------------------------------------------------------------

    def speak(self, args: dict[str, Any], call: Call) -> Any:
        words = _required_text(args, "text")
        self._guard_hosted(args)
        self.api.headers()
        plan = None if self.hosted else self.outputs.plan(args.get("save_to"), stamp("speech"))
        formats = {"mp3": "mp3", "wav": "wav", "flac": "flac", "opus": "opus", "ogg": "opus"}
        chosen = args.get("format") or formats.get((plan[2] if plan else None) or "", "mp3")
        body: dict[str, Any] = {
            "model": args.get("model") or TTS_MODEL,
            "voice": args.get("voice") or _voice_for(words),
            "language": args.get("language") or "Auto",
            "input": words,
            "response_format": chosen,
        }
        if args.get("speed") not in (None, 1):
            body["speed"] = args["speed"]

        def work(stop: threading.Event) -> dict[str, Any]:
            raw = paid_bytes(self.api.post_json("/audio/speech", body, stop), MAX_AUDIO)
            mime = sniff(raw)
            if not mime.startswith("audio/"):
                raise Unanswered("no audio came back")
            ext = "opus" if plan and plan[2] == "opus" else extension(mime)
            result = {
                "model": body["model"],
                "voice": body["voice"],
                "characters": len(words),
            }
            if self.hosted:
                result["_audio"] = (base64.b64encode(raw).decode("ascii"), mime)
            else:
                result["saved_to"] = self.outputs.save(plan, raw, ext)
            return result

        call.stage = "making speech"
        key = fingerprint("speech", body, args.get("save_to"))
        if not self.hosted:
            return self._finish(key, work, call)
        done, reused = self.paid.run(key, work, call)
        done = dict(done)
        data, mime = done.pop("_audio")
        if reused:
            done["note"] = REUSED
        return [
            {"type": "audio", "data": data, "mimeType": mime},
            text(done),
        ]

    def transcribe(self, args: dict[str, Any], call: Call) -> Any:
        self._guard_hosted(args, args.get("audio"))
        self.api.headers()
        raw, name, mime = load_media(args["audio"], ("audio/", "video/"), MAX_AUDIO)
        plan = self.outputs.plan(args.get("save_to"), stamp("transcript"))
        fields = {"model": args.get("model") or STT_MODEL}
        fields.update({k: args[k] for k in ("language", "prompt") if args.get(k)})

        def work(stop: threading.Event) -> dict[str, Any]:
            body, kind = multipart(fields, [("file", name, raw, mime)])
            payload = paid_json(self.api.post_paid("/audio/transcriptions", body, kind, stop))
            if not isinstance(payload.get("text"), str):
                raise Unanswered("it had no transcript")
            words = self.api.settings.redact(payload["text"])
            result: dict[str, Any] = {"model": fields["model"], "characters": len(words)}
            if self.hosted:
                result["text"] = words
                return result
            if "save_to" in args or len(words) > INLINE_CHARS:
                ext = "md" if plan[2] == "md" else "txt"
                result["saved_to"] = self.outputs.save(plan, words.encode("utf-8"), ext)
            result["text"] = words if len(words) <= INLINE_CHARS else words[:HEAD_CHARS]
            if len(words) > INLINE_CHARS:
                result["note"] = "Only the start is shown here; the file holds everything."
            elif not words.strip():
                result["note"] = "No speech was recognised."
            return result

        call.stage = "transcribing"
        return self._finish(fingerprint("transcribe", fields, raw, args.get("save_to")), work, call)

    # -- images ------------------------------------------------------------------------

    def generate_image(self, args: dict[str, Any], call: Call) -> Any:
        return self._image(args, [], call)

    def edit_image(self, args: dict[str, Any], call: Call) -> Any:
        self._guard_hosted(args, args.get("images") or [])
        images = [load_media(ref, ("image/",), MAX_IMAGE) for ref in args["images"]]
        if sum(len(raw) for raw, _, _ in images) > MAX_IMAGES_TOTAL:
            raise ToolError("All images together may be at most 32 MiB.")
        return self._image(args, images, call)

    def _image(
        self, args: dict[str, Any], sources: list[tuple[bytes, str, str]], call: Call
    ) -> Any:
        prompt = _required_text(args, "prompt")
        self._guard_hosted(args)
        self.api.headers()
        size = args.get("size") or "landscape"
        size = IMAGE_SIZES.get(size, size)
        if size != "auto" and not re.fullmatch(r"\d{2,5}x\d{2,5}", size):
            raise ToolError("size must be landscape, square, portrait, auto or WIDTHxHEIGHT.")
        plan = None if self.hosted else self.outputs.plan(args.get("save_to"), stamp("image"))
        fields: dict[str, Any] = {
            "model": args.get("model") or self.api.settings.image_model,
            "prompt": prompt,
            "size": size,
        }
        asked_ext = plan[2] if plan else None
        asked = {"jpg": "jpeg"}.get(asked_ext or "", asked_ext)
        chosen = args.get("format") or (asked if asked in ("png", "jpeg", "webp") else None)
        if chosen:
            fields["output_format"] = chosen
        fields.update({k: args[k] for k in ("quality", "background", "n") if args.get(k)})

        def work(stop: threading.Event) -> dict[str, Any]:
            if sources:
                files = [("image", name, raw, mime) for raw, name, mime in sources]
                body, kind = multipart(fields, files)
                reply = self.api.post_paid("/images/edits", body, kind, stop)
            else:
                reply = self.api.post_json("/images/generations", fields, stop)
            payload = paid_json(reply)
            items = [
                item
                for item in payload.get("data") or []
                if isinstance(item, dict) and (item.get("b64_json") or item.get("url"))
            ]
            paths: list[str] = []
            blobs: list[tuple[str, str]] = []
            problems: list[str] = []
            for item in items:
                try:
                    if self.hosted:
                        raw, mime = self._image_bytes(item)
                        blobs.append((base64.b64encode(raw).decode("ascii"), mime))
                    else:
                        paths.append(self._save_image(item, plan))
                except (Unanswered, ToolError, OSError) as exc:
                    problems.append(self.api.settings.redact(str(exc)))
            got = len(blobs) if self.hosted else len(paths)
            if not got:
                if len(problems) == 1 and "may already have been billed" in problems[0]:
                    raise ToolError(problems[0])
                detail = "; ".join(problems) if problems else "no picture came back"
                raise Unanswered(detail)
            result: dict[str, Any] = {"model": fields["model"]}
            if self.hosted:
                result["_images"] = blobs
            else:
                result["saved_to"] = paths
            result["size"] = str(payload.get("size") or size)
            wanted = int(fields.get("n") or 1)
            if got != wanted or problems:
                notes = []
                if got != wanted:
                    notes.append(f"Requested {wanted} pictures, received {got}.")
                if problems:
                    notes.append(f"Some items could not be saved: {'; '.join(problems)}.")
                notes.append("Already billed; do not reorder the saved picture(s).")
                result["warning"] = " ".join(notes)
            if isinstance(payload.get("usage"), dict):
                result["usage"] = payload["usage"]
            return result

        call.stage = "making the picture"
        source_blobs = [raw for raw, _, _ in sources]
        key = fingerprint("image", fields, args.get("save_to"), *source_blobs)
        if self.hosted:
            done, reused = self.paid.run(key, work, call)
            done = dict(done)
            images = done.pop("_images")
            if reused:
                done["note"] = REUSED
            return [
                {"type": "image", "data": data, "mimeType": mime} for data, mime in images
            ] + [text(done)]
        content = self._finish(key, work, call)
        if args.get("preview"):
            content += _previews(json.loads(content[0]["text"])["saved_to"])
        return content

    def _image_bytes(self, item: dict[str, Any]) -> tuple[bytes, str]:
        if item.get("b64_json"):
            if len(str(item["b64_json"])) > MAX_IMAGE * 4 // 3 + 1024:
                raise Unanswered("the picture was too large")
            try:
                raw = base64.b64decode(
                    str(item["b64_json"]).partition("base64,")[2] or item["b64_json"]
                )
            except (binascii.Error, ValueError):
                raise Unanswered("the picture was damaged") from None
            mime = sniff(raw)
            if not mime.startswith("image/"):
                raise Unanswered("the result was not a picture")
            return raw, mime
        plan = self.outputs.plan(None, stamp("image"))
        try:
            path = self._download(str(item["url"]), plan, "png", MAX_IMAGE)
        except (NoAnswer, NotSent) as exc:
            raise Unanswered(str(exc)) from None
        try:
            with open(path, "rb") as handle:
                raw = handle.read(MAX_IMAGE + 1)
        finally:
            os.unlink(path)
        mime = sniff(raw)
        if not mime.startswith("image/") or len(raw) > MAX_IMAGE:
            raise Unanswered("the result was not a usable picture")
        return raw, mime

    def _save_image(self, item: dict[str, Any], plan: tuple[str, str, Optional[str]]) -> str:
        if item.get("b64_json"):
            if len(str(item["b64_json"])) > MAX_IMAGE * 4 // 3 + 1024:
                raise Unanswered("the picture was too large")
            try:
                raw = base64.b64decode(
                    str(item["b64_json"]).partition("base64,")[2] or item["b64_json"]
                )
            except (binascii.Error, ValueError):
                raise Unanswered("the picture was damaged") from None
            mime = sniff(raw)
            if not mime.startswith("image/"):
                raise Unanswered("the result was not a picture")
            return self.outputs.save(plan, raw, extension(mime))
        ext = plan[2] if plan[2] in ("png", "jpg", "jpeg", "webp") else "png"
        try:
            return self._download(str(item["url"]), plan, ext)
        except (NoAnswer, NotSent) as exc:
            raise Unanswered(str(exc)) from None

    def _download(
        self, url: str, plan: tuple[str, str, Optional[str]], ext: str,
        max_bytes: int = MAX_VIDEO,
    ) -> str:
        return download(
            url,
            lambda: self.outputs.open_new(plan[0], plan[1], ext),
            trusted_origin=self.api.settings.base_url,
            timeout=120.0,
            max_bytes=max_bytes,
        )

    def _finish(self, key: str, work: Any, call: Call) -> list[dict[str, Any]]:
        result, reused = self.paid.run(key, work, call)
        return [text(dict(result, note=REUSED) if reused else result)]

    # -- video -------------------------------------------------------------------------

    def start_video(self, args: dict[str, Any], call: Call) -> Any:
        self._guard_hosted(args, args.get("image"))
        prompt = _required_text(args, "prompt")
        self.api.headers()
        ratio, resolution = args.get("aspect_ratio") or "16:9", args.get("resolution") or "768p"
        seconds = args.get("seconds") or 6
        size = VIDEO_SIZES[ratio][resolution]
        model = args.get("model") or VIDEO_MODEL
        image = load_media(args["image"], ("image/",), MAX_IMAGE) if args.get("image") else None
        fields: dict[str, Any] = {
            "model": model,
            "prompt": prompt,
            "seconds": seconds,
            "size": size,
        }
        key = fingerprint("video", fields, image[0] if image else b"")
        new_take = args.get("new_take") is True
        cost = self._video_cost(model, resolution, seconds)
        redact = self.api.settings.redact
        about = {
            "key": key, "model": redact(model), "prompt": redact(prompt)[:200], "seconds": seconds,
            "resolution": resolution, "aspect_ratio": ratio, "estimated_cost_usd": cost,
        }  # fmt: skip

        def work(stop: threading.Event) -> dict[str, Any]:
            # Written first: should this process die, the order can still be found.
            pending = self.jobs.reserve(about, new_take)
            try:
                if image:
                    files = [("input_reference", image[1], image[0], image[2])]
                    body, kind = multipart(fields, files)
                    reply = self.api.post_paid("/videos", body, kind, stop)
                else:
                    reply = self.api.post_json("/videos", fields, stop)
                payload = paid_json(reply)
            except HttpFailure as exc:
                if not exc.maybe_billed:
                    self.jobs.remove(pending)
                raise
            except NotBilled:
                self.jobs.remove(pending)
                raise
            job_id = payload.get("id")
            status = payload.get("status", "queued")
            if not isinstance(job_id, str) or not self._valid_job_id(job_id):
                raise Unanswered("it had no usable job ID")
            if not isinstance(status, str) or status.lower() not in VIDEO_ACTIVE + VIDEO_DONE:
                raise Unanswered(f"check job {job_id} with opengateway_video_status")
            try:
                return self.jobs.save(job_id, pending=pending, status=status.lower())
            except (OSError, ToolError) as exc:
                raise ToolError(
                    f"Job {job_id} may already have been billed. Local recording failed; "
                    "use this ID with opengateway_video_status. Do not reorder."
                ) from exc

        call.stage = "ordering the video"
        job, _ = self.paid.run(fingerprint(key, new_take), work, call)
        return dict(
            _public(job),
            next="Rendering takes minutes. Call opengateway_video_status with this job_id; "
            "never start the same video again.",
        )

    def _valid_job_id(self, value: str) -> bool:
        return (
            bool(re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.:-]{0,255}", value))
            and not value.startswith("unconfirmed-")
            and self.api.settings.key not in value
        )

    def _video_cost(self, model: str, resolution: str, seconds: int) -> Optional[float]:
        pricing = self.api.find_model(model).get("pricing")
        rates = pricing.get("video_per_second") if isinstance(pricing, dict) else None
        for size, price in rates.items() if isinstance(rates, dict) else ():
            if size.lower() == resolution.lower():
                try:
                    return round(float(price) * seconds, 4)
                except (TypeError, ValueError):
                    pass
        return None

    def video_status(self, args: dict[str, Any], call: Call) -> Any:
        self._guard_hosted(args)
        self.api.headers()
        job_id = (args.get("job_id") or "").strip()
        if not job_id:
            jobs = [self._public_hosted(job) for job in self.jobs.recent()]
            return {"recent_jobs": jobs} if jobs else "No video has been ordered from here yet."
        if job_id.startswith("unconfirmed-"):
            raise ToolError("OpenGateway never confirmed this order, so it has no job to look up.")
        if not self._valid_job_id(job_id):
            raise ToolError("Invalid video job ID.")
        known = self.jobs.get(job_id) or {}
        plan = self.outputs.plan(args.get("save_to"), stamp("video"))
        if known.get("file") and os.path.isfile(known["file"]):
            if self.hosted:
                return self._video_blob(known["file"], known)
            if args.get("save_to"):
                return dict(_public(known), saved_to=self._copy(known["file"], plan))
            return _public(known)
        path = f"/videos/{quote(job_id, safe='')}"
        deadline = time.monotonic() + args.get("wait_seconds", 45)
        while True:
            job = self._read_job(path)
            status = str((job or {}).get("status") or "unknown").lower()
            if job is not None and (
                job.get("id", job_id) != job_id
                or status not in VIDEO_ACTIVE + VIDEO_DONE + VIDEO_OVER
                or (job.get("error") is not None and status not in VIDEO_OVER)
            ):
                raise ToolError("Invalid video status. Check the same job_id later; do not reorder.")
            call.stage = f"video is {status}"
            if status in VIDEO_DONE + VIDEO_OVER or time.monotonic() >= deadline:
                break
            call.sleep(min(6.0, max(0.5, deadline - time.monotonic())))
        if job is None:
            raise ToolError("OpenGateway doesn't answer about this job right now. Try again later.")
        if status in VIDEO_OVER:
            error = job.get("error")
            reason = error.get("message") if isinstance(error, dict) else error
            self.jobs.save(job_id, status=status)
            raise ToolError(f"The video job ended as {status}: {reason or 'no reason given'}.")
        if status not in VIDEO_DONE:
            known = self.jobs.save(job_id, status=status)
            result = self._public_hosted(known)
            if job.get("progress") is not None:
                result["progress"] = job["progress"]
            result["next"] = "Still rendering. Ask again in a minute; don't start it again."
            return result
        saved = self._fetch_video(path, job, plan, call)
        record = self.jobs.save(job_id, status=status, file=saved)
        if self.hosted:
            return self._video_blob(saved, record)
        return _public(record)

    def _public_hosted(self, job: dict[str, Any]) -> dict[str, Any]:
        public = _public(job)
        if self.hosted:
            public.pop("saved_to", None)
        return public

    def _video_blob(self, path: str, record: dict[str, Any]) -> Any:
        cap = 64 * MIB
        if os.path.getsize(path) > cap:
            raise ToolError(
                "The finished video is larger than the hosted inline limit (64 MiB); "
                "fetch it with the local server and the same key and job_id."
            )
        with open(path, "rb") as handle:
            raw = handle.read(cap + 1)
        return [
            {
                "type": "resource",
                "resource": {
                    "uri": f"opengateway://video/{record.get('job_id', 'result')}.mp4",
                    "mimeType": "video/mp4",
                    "blob": base64.b64encode(raw).decode("ascii"),
                },
            },
            text(self._public_hosted(record)),
        ]

    def _copy(self, source: str, plan: tuple[str, str, Optional[str]]) -> str:
        handle, path = self.outputs.open_new(plan[0], plan[1], "mp4")
        with handle, open(source, "rb") as original:
            shutil.copyfileobj(original, handle)
        return path

    def _read_job(self, path: str) -> Optional[dict[str, Any]]:
        """The job as OpenGateway sees it, or None for trouble that may pass."""
        try:
            with self.api.get(path) as reply:
                if reply.status == 200:
                    payload = reply.json()
                    return payload if isinstance(payload, dict) else None
                if reply.status >= 500 or reply.status in (408, 425, 429):
                    return None
                raise self.api.failure(reply.status, *read_error(reply), paid=False)
        except NoAnswer:
            return None
        except HttpFailure:
            raise
        except ToolError:
            return None

    def _fetch_video(
        self, path: str, job: dict[str, Any], plan: tuple[str, str, Optional[str]], call: Call
    ) -> str:
        call.stage = "downloading the video"
        trouble = "no file was offered"
        for attempt in range(3):
            if attempt:
                call.sleep(2.0 * attempt)
            try:
                saved = self._fetch_video_once(path, job, plan)
                if saved:
                    with open(saved, "rb") as stream:
                        mime = sniff(stream.read(32))
                    if mime != "video/mp4":
                        os.unlink(saved)
                        raise ToolError("Not an MP4. Check the same job_id later; do not reorder.")
                    return saved
            except (NoAnswer, NotSent) as exc:
                trouble = str(exc)
        raise ToolError(
            f"The video is finished, but the download failed ({trouble}). Nothing is lost: call "
            "opengateway_video_status again later. Don't start the video again."
        )

    def _fetch_video_once(
        self, path: str, job: dict[str, Any], plan: tuple[str, str, Optional[str]]
    ) -> Optional[str]:
        url = f"{self.api.settings.base_url}{path}/content"
        with send("GET", url, headers=self.api.headers(), timeout=120.0) as reply:
            if reply.status == 200:
                return save_stream(
                    reply, lambda: self.outputs.open_new(plan[0], plan[1], "mp4"), MAX_VIDEO
                )
            location = reply.headers.get("Location")
            if reply.status in REDIRECTS and location:
                return self._download(urljoin(url, location), plan, "mp4")
            trouble = f"HTTP {reply.status}"
        direct = str(job.get("url") or job.get("video_url") or "")
        if direct:
            return self._download(direct, plan, "mp4")
        raise NoAnswer(trouble)

    # -- judgments and vectors ---------------------------------------------------------

    def decide(self, args: dict[str, Any], call: Call) -> Any:
        self._guard_hosted(args, args.get("images") or [], args.get("video_frames") or [])
        state = _structured(_required_text(args, "content"))
        questions = _questions(args["questions"])
        self.api.headers()
        images = self._data_urls(args.get("images") or [])
        frames = self._data_urls(args.get("video_frames") or [])
        body: dict[str, Any] = {
            "model": args.get("model")
            or (DECIDE_IMAGE_MODEL if images or frames else DECIDE_TEXT_MODEL),
            "state": state,
            "questions": questions,
        }
        if images:
            body["images"] = images
        if frames:
            body["videos"] = [{"frames": frames, "fps": args.get("fps") or 1.0}]

        def work(stop: threading.Event) -> dict[str, Any]:
            payload = paid_json(self.api.post_json("/decisions", body, stop))
            answers = payload.get("answers")
            if not isinstance(answers, dict) or not questions.keys() <= answers.keys():
                raise Unanswered("it had no answers")
            return {
                "answers": {name: _answer(value) for name, value in answers.items()},
                "model": payload.get("model") or body["model"],
                "usage": payload.get("usage") or {},
            }

        call.stage = "judging"
        return self._finish(fingerprint("decide", body), work, call)

    def embed(self, args: dict[str, Any], call: Call) -> Any:
        self._guard_hosted(args)
        texts, query, documents = args.get("texts"), args.get("query"), args.get("documents")
        if texts and (query or documents):
            raise ToolError("Give either texts, or query with documents, not both.")
        if not texts and not (query and documents):
            raise ToolError("Give texts to embed, or query with documents to rank them.")
        self.api.headers()
        model = args.get("model") or EMBED_MODEL
        size = args.get("dimensions")
        plan = self.outputs.plan(args.get("save_to"), stamp("embeddings"))
        key = fingerprint("embed", args)

        def work(stop: threading.Event) -> dict[str, Any]:
            usage: dict[str, float] = {}
            if texts:
                kind = args.get("input_type") or "document"
                vectors = self._vectors(texts, kind, model, size, usage, stop)
                rows = [{"index": i, "embedding": v} for i, v in enumerate(vectors)]
                full = {"model": model, "input_type": kind, "data": rows, "usage": usage}
                result: dict[str, Any] = {"count": len(vectors)}
            else:
                asked = self._vectors([query], "query", model, size, usage, stop)[0]
                vectors = self._vectors(documents, "document", model, size, usage, stop)
                ranking = sorted(
                    (
                        {"index": i, "score": round(_cosine(asked, v), 6), "text": d[:160]}
                        for i, (d, v) in enumerate(zip(documents, vectors))
                    ),
                    key=lambda row: -row["score"],
                )
                rows = [{"index": i, "embedding": v} for i, v in enumerate(vectors)]
                full = {"model": model, "query": query, "query_embedding": asked, "data": rows}
                full.update(ranking=ranking, usage=usage)
                result = {"count": len(vectors), "ranking": ranking[:50]}
            result.update(model=model, dimensions=len(vectors[0]), usage=usage)
            if self.hosted:
                result["data"] = full["data"]
                if not texts:
                    result["query_embedding"] = full["query_embedding"]
            elif texts or "save_to" in args:
                raw = self.api.settings.redact(json.dumps(full, ensure_ascii=False)).encode("utf-8")
                result["saved_to"] = self.outputs.save(plan, raw, "json")
            return result

        call.stage = "embedding"
        return self._finish(key, work, call)

    def _vectors(
        self, texts: list[str], kind: str, model: str, size: Any,
        usage: dict[str, float], stop: threading.Event,
    ) -> list[list[float]]:
        vectors: list[list[float]] = []
        used: list[str] = []
        for start in range(0, len(texts), EMBED_BATCH):
            batch = texts[start : start + EMBED_BATCH]
            body: dict[str, Any] = {"model": model, "input": batch, "input_type": kind}
            if size:
                body["dimensions"] = size
            key = fingerprint(body)
            # Batches that were paid for survive a later batch's failure.
            if key not in self._embedded:
                payload = paid_json(self.api.post_json("/embeddings", body, stop))
                try:
                    items = sorted(payload["data"], key=lambda item: int(item.get("index", 0)))
                    found = [[float(x) for x in item["embedding"]] for item in items]
                except (KeyError, TypeError, ValueError, AttributeError):
                    raise Unanswered("the vectors had an unexpected form") from None
                if len(found) != len(batch):
                    raise Unanswered(f"{len(found)} vectors came for {len(batch)} texts")
                self._embedded[key] = (found, payload.get("usage") or {})
            found, spent = self._embedded[key]
            used.append(key)
            vectors += found
            for name, value in spent.items():
                if isinstance(value, (int, float)):
                    usage[name] = usage.get(name, 0) + value
        for key in used:
            self._embedded.pop(key, None)
        return vectors

    # -- free look-ups -----------------------------------------------------------------

    def credits(self, args: dict[str, Any], call: Call) -> Any:
        with self.api.get("/credits") as reply:
            if reply.status != 200:
                raise self.api.failure(reply.status, *read_error(reply), paid=False)
            try:
                return reply.json()
            except NoAnswer as exc:
                raise ToolError(f"The balance could not be read: {exc}.") from None

    def generation_cost(self, args: dict[str, Any], call: Call) -> Any:
        return get_settled(self.api, _required_text(args, "generation_id").strip(), call)

    def list_models(self, args: dict[str, Any], call: Call) -> Any:
        wanted = ENDPOINTS.get(args.get("use_for") or "", ())
        search = (args.get("search") or "").lower()
        rows = []
        for model in self.api.models(public=bool(args.get("whole_catalog"))):
            endpoints = model.get("endpoints") or []
            if str(model.get("status")).lower() != "active" or search not in model["id"].lower():
                continue
            if wanted and not any(name in endpoints for name in wanted):
                continue
            kinds = [kind for kind, names in ENDPOINTS.items() if set(names) & set(endpoints)]
            modalities = model.get("modalities") or {}
            row = {"id": model["id"], "price": price_text(model), "use_for": kinds}
            if modalities.get("input"):
                row["reads"] = modalities["input"]
            if model.get("context_window"):
                row["context"] = model["context_window"]
            rows.append(row)
        rows.sort(key=lambda row: row["id"])
        shown = rows if len(rows) <= 40 else [{"id": r["id"], "price": r["price"]} for r in rows]
        lines = [json.dumps(row, ensure_ascii=False) for row in shown]
        whose = "in the public catalog" if args.get("whole_catalog") else "this key may use"
        return "\n".join([f"{len(rows)} models {whose}:"] + lines)


# --- chat requests -----------------------------------------------------------------------


def _chat_request(
    args: dict[str, Any], model: str, prompt: str, images: list[str], use_responses: bool
) -> tuple[str, dict[str, Any]]:
    body: dict[str, Any] = {"model": model, "stream": True}
    if args.get("temperature") is not None:
        body["temperature"] = args["temperature"]
    limit, effort = args.get("max_output_tokens"), args.get("reasoning_effort")
    if use_responses:
        parts = [{"type": "input_image", "image_url": url} for url in images]
        parts.append({"type": "input_text", "text": prompt})
        body["input"] = [{"type": "message", "role": "user", "content": parts}]
        if args.get("system"):
            body["instructions"] = args["system"]
        if limit:
            body["max_output_tokens"] = limit
        if effort:
            body["reasoning"] = {"effort": effort}
        if args.get("json"):
            body["text"] = {"format": {"type": "json_object"}}
        return "/responses", body
    content: Any = prompt
    if images:
        content = [{"type": "image_url", "image_url": {"url": url}} for url in images]
        content.append({"type": "text", "text": prompt})
    body["messages"] = [{"role": "user", "content": content}]
    if args.get("system"):
        body["messages"].insert(0, {"role": "system", "content": args["system"]})
    body["stream_options"] = {"include_usage": True}
    if limit:
        body["max_completion_tokens"] = limit
    if effort:
        body["reasoning_effort"] = effort
    if args.get("json"):
        body["response_format"] = {"type": "json_object"}
    return "/chat/completions", body


def _events(reply: Reply) -> Iterator[dict[str, Any]]:
    """The JSON payloads of an event stream; a plain JSON answer counts as one event."""
    if reply.content_type != "text/event-stream":
        payload = reply.json()
        if isinstance(payload, dict):
            yield payload
        return
    for line in reply.lines():
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if data == "[DONE]":
            yield {"done": True}
            return
        try:
            payload = json.loads(data)
        except ValueError:
            continue
        if isinstance(payload, dict):
            yield payload


def _read_chat(reply: Reply) -> dict[str, Any]:
    """Collect a streamed answer of either endpoint."""
    said: list[str] = []
    facts: dict[str, Any] = {}
    ended, trouble = False, ""
    try:
        with reply:
            for event in _events(reply):
                kind = str(event.get("type") or "")
                error = event.get("error")
                if error or kind in ("error", "response.failed"):
                    error = error or (event.get("response") or {}).get("error") or event
                    message = error.get("message") if isinstance(error, dict) else error
                    trouble = str(message or "the model failed")[:400]
                    break
                if event.get("done"):
                    ended = True
                    break
                if kind.startswith("response.") or event.get("object") == "response":
                    ended = _read_response_event(event, kind, said, facts) or ended
                else:
                    ended = _read_chat_event(event, said, facts) or ended
    except NoAnswer as exc:
        trouble = str(exc)
    if trouble or not ended or not (said or facts.get("finish")):
        found = "".join(said)
        lookup = facts.get("id") and f" opengateway_generation_cost with {facts['id']} shows it."
        parts = [f"The answer broke off ({trouble or 'the stream ended early'})."]
        parts.append(f"It may already have been billed, so it was not asked again.{lookup or ''}")
        if found:
            parts.append(f"Received so far:\n{found[:INLINE_CHARS]}")
        raise ToolError(" ".join(parts))
    facts["text"] = "".join(said)
    if facts.get("finish") in ("length", "max_output_tokens"):
        facts["note"] = "Cut off at the token limit; raise max_output_tokens if it matters."
    return facts


def _usage(usage: Any, facts: dict[str, Any]) -> None:
    if not isinstance(usage, dict):
        return
    facts["tokens_in"] = usage.get("prompt_tokens", usage.get("input_tokens"))
    facts["tokens_out"] = usage.get("completion_tokens", usage.get("output_tokens"))
    if usage.get("cost") is not None:
        facts["cost_usd"] = usage["cost"]


def _read_chat_event(event: dict[str, Any], said: list[str], facts: dict[str, Any]) -> bool:
    ended = False
    for name in ("id", "model"):
        if event.get(name):
            facts[name] = event[name]
    _usage(event.get("usage"), facts)
    for choice in event.get("choices") or []:
        part = choice.get("delta") or choice.get("message") or {}
        content = part.get("content")
        if isinstance(content, list):
            content = "".join(str(p.get("text") or "") for p in content if isinstance(p, dict))
        if content:
            said.append(str(content))
        if choice.get("finish_reason"):
            facts["finish"] = choice["finish_reason"]
            ended = True
    return ended


def _read_response_event(
    event: dict[str, Any], kind: str, said: list[str], facts: dict[str, Any]
) -> bool:
    if kind == "response.output_text.delta":
        said.append(str(event.get("delta") or ""))
        return False
    response = event.get("response") if kind else event
    if not isinstance(response, dict):
        return False
    for name in ("id", "model"):
        if response.get(name):
            facts[name] = response[name]
    if kind not in ("", "response.completed", "response.incomplete"):
        return False
    _usage(response.get("usage"), facts)
    facts["finish"] = response.get("status") or "completed"
    if facts["finish"] == "incomplete":
        facts["finish"] = (response.get("incomplete_details") or {}).get("reason") or "incomplete"
    if not said:
        for item in response.get("output") or []:
            for part in (item.get("content") or []) if isinstance(item, dict) else []:
                if isinstance(part, dict) and part.get("type") == "output_text":
                    said.append(str(part.get("text") or ""))
    return True


# --- small helpers -----------------------------------------------------------------------


def _voice_for(words: str) -> str:
    if re.search(r"[\uac00-\ud7a3]", words):
        return "sohee"
    if re.search(r"[\u3040-\u30ff]", words):
        return "ono_anna"
    return "vivian" if re.search(r"[\u4e00-\u9fff]", words) else "ryan"


def _previews(paths: list[str]) -> list[dict[str, Any]]:
    content = []
    for path in paths[:4]:
        with open(path, "rb") as handle:
            raw = handle.read(PREVIEW_BYTES + 1)
        if len(raw) > PREVIEW_BYTES:
            content.append(text(f"{os.path.basename(path)} is over 1 MB, so it isn't shown here."))
            continue
        data = base64.b64encode(raw).decode("ascii")
        content.append({"type": "image", "data": data, "mimeType": sniff(raw) or "image/png"})
    return content


def _public(job: dict[str, Any]) -> dict[str, Any]:
    """A job as the model should see it."""
    names = ("status", "seconds", "resolution", "aspect_ratio", "model", "prompt")
    result = {"job_id": job.get("id")}
    result.update({name: job[name] for name in names if job.get(name) is not None})
    if job.get("estimated_cost_usd") is not None:
        result["estimated_cost_usd"] = job["estimated_cost_usd"]
    if job.get("file"):
        result["saved_to"] = job["file"]
    if job.get("created"):
        result["ordered"] = time.strftime("%Y-%m-%d %H:%M", time.localtime(job["created"]))
    return result


def _structured(value: str) -> Any:
    """JSON objects and arrays go to the model as such, so questions can point at fields."""
    if value.lstrip()[:1] in ("{", "["):
        try:
            return json.loads(value)
        except ValueError:
            pass
    return value


def _questions(asked: list[dict[str, Any]]) -> dict[str, Any]:
    questions: dict[str, Any] = {}
    for item in asked:
        name = item["id"].strip()
        if not name or name in questions:
            raise ToolError("Every question needs its own non-empty id.")
        question: dict[str, Any] = {"instructions": item["question"]}
        if item["type"] == "yes_no":
            question["type"] = "noul"
            criteria = {"true": item.get("yes_means"), "false": item.get("no_means")}
            if any(criteria.values()):
                question["criteria"] = criteria
        elif item["type"] == "choice":
            options = item.get("options") or []
            if len({option["name"] for option in options}) < 2:
                raise ToolError(f"Question {name} is a choice, so it needs two or more options.")
            question["type"] = "choice"
            question["criteria"] = {o["name"]: o.get("description") for o in options}
        else:
            if len(item.get("levels") or []) < 2:
                raise ToolError(f"Question {name} is a score, so it needs two or more levels.")
            question["type"] = "score"
            question["criteria"] = item["levels"]
        questions[name] = question
    return questions


def _answer(value: Any) -> Any:
    if isinstance(value, dict) and value.get("type") == "noul":
        return {"type": "yes_no", "probability_of_yes": value.get("noul")}
    return value


def _cosine(a: list[float], b: list[float]) -> float:
    length = math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(x * x for x in b))
    return sum(x * y for x, y in zip(a, b)) / length if length else 0.0
