"""The tools an agent sees. Each one checks everything it can before it spends anything."""

from __future__ import annotations

import base64
import binascii
import json
import math
import os
import re
import shutil
import time
from collections.abc import Iterator
from typing import Any, Optional
from urllib.parse import quote, urljoin

from .api import (
    Api,
    HttpFailure,
    Unanswered,
    get_settled,
    paid_bytes,
    paid_json,
    price_text,
    read_error,
)
from .files import Outputs, data_url, extension, load_media, sniff, stamp
from .jobs import JobStore
from .mcp_stdio import Call, Tool, ToolError, text
from .once import PaidCalls, fingerprint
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

TTS_MODEL = "sionic-ai/qwen3-tts-1.7b"
STT_MODEL = "sionic-ai/qwen3-asr-1.7b"
VIDEO_MODEL = "minimax/MiniMax-H3"
DECIDE_TEXT_MODEL = "sionic-ai/decider-4b"
DECIDE_IMAGE_MODEL = "sionic-ai/jev-omni"
EMBED_MODEL = "sionic-ai/comsat-embed-ko-8b-preview"

IMAGE_SIZES = {"landscape": "1536x1024", "square": "1024x1024", "portrait": "1024x1536"}
VIDEO_SIZES = {
    "16:9": {"480p": "832x468", "768p": "1344x756", "2K": "2560x1440"},
    "9:16": {"480p": "468x832", "768p": "756x1344", "2K": "1440x2560"},
    "1:1": {"480p": "480x480", "768p": "768x768", "2K": "1440x1440"},
    "4:3": {"480p": "640x480", "768p": "1024x768", "2K": "1920x1440"},
    "3:4": {"480p": "480x640", "768p": "768x1024", "2K": "1440x1920"},
    "21:9": {"480p": "1120x480", "768p": "1792x768", "2K": "3360x1440"},
}
VIDEO_DONE = ("completed", "succeeded")
VIDEO_OVER = ("failed", "cancelled", "canceled", "expired")
SAME_VIDEO_S = 24 * 3600
EMBED_BATCH = 128
ENDPOINTS = {
    "chat": ("chat_completions", "responses"),
    "text_to_speech": ("audio_speech",),
    "transcription": ("audio_transcriptions",),
    "image": ("images_generations",),
    "image_edit": ("images_edits",),
    "video": ("videos",),
    "decision": ("decisions",),
    "embedding": ("embeddings",),
}

SAVE_TO = {
    "type": "string",
    "description": "Absolute folder or file path for the result, such as the workspace. Existing "
    "files are never overwritten. Default: this server's own outputs folder.",
}
PREVIEW = {
    "type": "boolean",
    "description": "Also put the picture itself into the answer when it is under 1 MB. "
    "Default false: the saved file's path is enough for most uses.",
}
REUSED = "This is the answer to the same request made a moment ago; it was not billed again."


def _strings(description: str, low: int, high: int) -> dict[str, Any]:
    items = {"type": "string"}
    return {
        "type": "array",
        "items": items,
        "minItems": low,
        "maxItems": high,
        "description": description,
    }


def _choice(description: str, *values: str) -> dict[str, Any]:
    return {"type": "string", "enum": list(values), "description": description}


def _string(description: str) -> dict[str, Any]:
    return {"type": "string", "description": description}


def _required_text(args: dict[str, Any], name: str) -> str:
    value = str(args.get(name) or "")
    if not value.strip():
        raise ToolError(f"{name} must not be empty.")
    return value


class Toolbox:
    def __init__(self, api: Api):
        self.api = api
        self.outputs = Outputs(api.settings.output_dir)
        self.jobs = JobStore(os.path.join(api.settings.data_dir, "jobs"))
        self.paid = PaidCalls()
        self._embedded: dict[str, tuple[list[list[float]], dict[str, Any]]] = {}

    # -- chat --------------------------------------------------------------------------

    def chat(self, args: dict[str, Any], call: Call) -> Any:
        prompt = _required_text(args, "prompt")
        model = args.get("model") or self.api.settings.chat_model
        images = self._data_urls(args.get("images") or [])
        self.api.headers()  # Stops here when there is no key.
        plan = self.outputs.plan(args.get("save_to"), stamp("chat")) if "save_to" in args else None
        endpoints = self.api.find_model(model).get("endpoints") or ["chat_completions"]
        use_responses = "chat_completions" not in endpoints and "responses" in endpoints
        key = fingerprint("chat", args, images)

        def work() -> dict[str, Any]:
            path, body = _chat_request(args, model, prompt, images, use_responses)
            try:
                reply = self.api.post_json(path, body)
            except HttpFailure as exc:
                if exc.code != "unsupported_endpoint" or use_responses:
                    raise
                path, body = _chat_request(args, model, prompt, images, True)
                reply = self.api.post_json(path, body)
            result = _read_chat(reply)
            answer = result.pop("text")
            if plan or len(answer) > INLINE_CHARS:
                target = plan or self.outputs.plan(None, stamp("chat"))
                ext = target[2] if target[2] in ("md", "txt", "json") else "md"
                result["saved_to"] = self.outputs.save(target, answer.encode("utf-8"), ext)
            if len(answer) > INLINE_CHARS:
                result["note"] = f"{len(answer)} characters; only the start is shown here."
                answer = answer[:HEAD_CHARS]
            return {"text": answer, "details": result}

        call.stage = f"waiting for {model}"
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
        self.api.headers()
        plan = self.outputs.plan(args.get("save_to"), stamp("speech"))
        formats = {"mp3": "mp3", "wav": "wav", "flac": "flac", "opus": "opus", "ogg": "opus"}
        chosen = args.get("format") or formats.get(plan[2] or "", "mp3")
        body: dict[str, Any] = {
            "model": args.get("model") or TTS_MODEL,
            "voice": args.get("voice") or _voice_for(words),
            "language": args.get("language") or "Auto",
            "input": words,
            "response_format": chosen,
        }
        if args.get("speed") not in (None, 1):
            body["speed"] = args["speed"]

        def work() -> dict[str, Any]:
            raw = paid_bytes(self.api.post_json("/audio/speech", body), MAX_AUDIO)
            mime = sniff(raw)
            if not mime.startswith("audio/"):
                raise Unanswered("no audio came back")
            ext = "opus" if plan[2] == "opus" else extension(mime)
            return {
                "saved_to": self.outputs.save(plan, raw, ext),
                "model": body["model"],
                "voice": body["voice"],
                "characters": len(words),
            }

        call.stage = "making speech"
        return self._finish(fingerprint("speech", body, args.get("save_to")), work, call)

    def transcribe(self, args: dict[str, Any], call: Call) -> Any:
        self.api.headers()
        raw, name, mime = load_media(args["audio"], ("audio/", "video/"), MAX_AUDIO)
        plan = self.outputs.plan(args.get("save_to"), stamp("transcript"))
        fields = {"model": args.get("model") or STT_MODEL}
        fields.update({k: args[k] for k in ("language", "prompt") if args.get(k)})

        def work() -> dict[str, Any]:
            body, kind = multipart(fields, [("file", name, raw, mime)])
            payload = paid_json(self.api.post_paid("/audio/transcriptions", body, kind))
            words = str(payload.get("text") or "")
            result: dict[str, Any] = {"model": fields["model"], "characters": len(words)}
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
        images = [load_media(ref, ("image/",), MAX_IMAGE) for ref in args["images"]]
        if sum(len(raw) for raw, _, _ in images) > MAX_IMAGES_TOTAL:
            raise ToolError("All images together may be at most 32 MiB.")
        return self._image(args, images, call)

    def _image(
        self, args: dict[str, Any], sources: list[tuple[bytes, str, str]], call: Call
    ) -> Any:
        prompt = _required_text(args, "prompt")
        self.api.headers()
        size = args.get("size") or "landscape"
        size = IMAGE_SIZES.get(size, size)
        if size != "auto" and not re.fullmatch(r"\d{2,5}x\d{2,5}", size):
            raise ToolError("size must be landscape, square, portrait, auto or WIDTHxHEIGHT.")
        plan = self.outputs.plan(args.get("save_to"), stamp("image"))
        fields: dict[str, Any] = {
            "model": args.get("model") or self.api.settings.image_model,
            "prompt": prompt,
            "size": size,
        }
        asked = {"jpg": "jpeg"}.get(plan[2] or "", plan[2])
        chosen = args.get("format") or (asked if asked in ("png", "jpeg", "webp") else None)
        if chosen:
            fields["output_format"] = chosen
        fields.update({k: args[k] for k in ("quality", "background", "n") if args.get(k)})

        def work() -> dict[str, Any]:
            if sources:
                files = [("image", name, raw, mime) for raw, name, mime in sources]
                body, kind = multipart(fields, files)
                reply = self.api.post_paid("/images/edits", body, kind)
            else:
                reply = self.api.post_json("/images/generations", fields)
            payload = paid_json(reply)
            paths = [
                self._save_image(item, plan)
                for item in payload.get("data") or []
                if isinstance(item, dict) and (item.get("b64_json") or item.get("url"))
            ]
            if not paths:
                raise Unanswered("no picture came back")
            result = {"saved_to": paths, "model": fields["model"]}
            result["size"] = str(payload.get("size") or size)
            if isinstance(payload.get("usage"), dict):
                result["usage"] = payload["usage"]
            return result

        call.stage = "making the picture"
        blobs = [raw for raw, _, _ in sources]
        key = fingerprint("image", fields, args.get("save_to"), *blobs)
        content = self._finish(key, work, call)
        if args.get("preview"):
            content += _previews(json.loads(content[0]["text"])["saved_to"])
        return content

    def _save_image(self, item: dict[str, Any], plan: tuple[str, str, Optional[str]]) -> str:
        if item.get("b64_json"):
            try:
                raw = base64.b64decode(
                    str(item["b64_json"]).partition("base64,")[2] or item["b64_json"]
                )
            except (binascii.Error, ValueError):
                raise Unanswered("the picture was damaged") from None
            return self.outputs.save(plan, raw, extension(sniff(raw), "png"))
        ext = plan[2] if plan[2] in ("png", "jpg", "jpeg", "webp") else "png"
        try:
            return self._download(str(item["url"]), plan, ext)
        except (NoAnswer, NotSent) as exc:
            raise Unanswered(str(exc)) from None

    def _download(self, url: str, plan: tuple[str, str, Optional[str]], ext: str) -> str:
        return download(
            url,
            lambda: self.outputs.open_new(plan[0], plan[1], ext),
            trusted_origin=self.api.settings.base_url,
            timeout=120.0,
            max_bytes=MAX_VIDEO,
        )

    def _finish(self, key: str, work: Any, call: Call) -> list[dict[str, Any]]:
        result, reused = self.paid.run(key, work, call)
        return [text(dict(result, note=REUSED) if reused else result)]

    # -- video -------------------------------------------------------------------------

    def start_video(self, args: dict[str, Any], call: Call) -> Any:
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
        if not args.get("new_take") and not self.paid.has(key):
            self._refuse_second_order(key)
        cost = self._video_cost(model, resolution, seconds)
        about = {
            "key": key, "model": model, "prompt": prompt[:200], "seconds": seconds,
            "resolution": resolution, "aspect_ratio": ratio, "estimated_cost_usd": cost,
        }  # fmt: skip
        pending = f"unconfirmed-{key[:12]}-{int(time.time())}"

        def work() -> dict[str, Any]:
            # Written first: should this process die, the order can still be found.
            self.jobs.save(pending, status="unconfirmed", **about)
            try:
                if image:
                    files = [("input_reference", image[1], image[0], image[2])]
                    body, kind = multipart(fields, files)
                    reply = self.api.post_paid("/videos", body, kind)
                else:
                    reply = self.api.post_json("/videos", fields)
                payload = paid_json(reply)
            except Unanswered:
                raise
            except HttpFailure as exc:
                if not exc.maybe_billed:
                    self.jobs.remove(pending)
                raise
            except ToolError:
                self.jobs.remove(pending)
                raise
            job_id = str(payload.get("id") or "").strip()
            if not job_id:
                raise Unanswered("it had no job ID")
            job = self.jobs.save(job_id, status=str(payload.get("status") or "queued"), **about)
            self.jobs.remove(pending)
            return job

        call.stage = "ordering the video"
        job, _ = self.paid.run(key, work, call)
        return dict(
            _public(job),
            next="Rendering takes minutes. Call opengateway_video_status with this job_id; "
            "never start the same video again.",
        )

    def _refuse_second_order(self, key: str) -> None:
        for job in self.jobs.recent():
            age = time.time() - float(job.get("created") or 0)
            if job.get("key") != key or age > SAME_VIDEO_S or job.get("status") in VIDEO_OVER:
                continue
            minutes = max(1, int(age // 60))
            if job["status"] == "unconfirmed":
                raise ToolError(
                    f"The same video was ordered {minutes} min ago and OpenGateway's answer never "
                    "arrived, so it may have been billed. Tell the user; if they want it ordered "
                    "again, pass new_take=true."
                )
            raise ToolError(
                f"The same video was already ordered {minutes} min ago as job {job['id']}, so "
                "nothing was ordered now. Fetch it with opengateway_video_status, or pass "
                "new_take=true if the user wants a second, separately billed take."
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
        job_id = (args.get("job_id") or "").strip()
        if not job_id:
            jobs = [_public(job) for job in self.jobs.recent()[:10]]
            return {"recent_jobs": jobs} if jobs else "No video has been ordered from here yet."
        known = self.jobs.get(job_id) or {}
        if known.get("status") == "unconfirmed":
            raise ToolError("OpenGateway never confirmed this order, so it has no job to look up.")
        self.api.headers()
        plan = self.outputs.plan(args.get("save_to"), stamp("video"))
        if known.get("file") and os.path.isfile(known["file"]):
            if args.get("save_to"):
                return dict(_public(known), saved_to=self._copy(known["file"], plan))
            return _public(known)
        path = f"/videos/{quote(job_id, safe='')}"
        deadline = time.monotonic() + args.get("wait_seconds", 45)
        while True:
            job = self._read_job(path)
            status = str((job or {}).get("status") or "unknown").lower()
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
            result = _public(known)
            if job.get("progress") is not None:
                result["progress"] = job["progress"]
            result["next"] = "Still rendering. Ask again in a minute; don't start it again."
            return result
        saved = self._fetch_video(path, job, plan, call)
        return _public(self.jobs.save(job_id, status=status, file=saved))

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

        def work() -> dict[str, Any]:
            payload = paid_json(self.api.post_json("/decisions", body))
            answers = payload.get("answers")
            if not isinstance(answers, dict):
                raise Unanswered("it had no answers")
            return {
                "answers": {name: _answer(value) for name, value in answers.items()},
                "model": payload.get("model") or body["model"],
                "usage": payload.get("usage") or {},
            }

        call.stage = "judging"
        return self._finish(fingerprint("decide", body), work, call)

    def embed(self, args: dict[str, Any], call: Call) -> Any:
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

        def work() -> dict[str, Any]:
            usage: dict[str, float] = {}
            if texts:
                kind = args.get("input_type") or "document"
                vectors = self._vectors(texts, kind, model, size, usage)
                rows = [{"index": i, "embedding": v} for i, v in enumerate(vectors)]
                full = {"model": model, "input_type": kind, "data": rows, "usage": usage}
                result: dict[str, Any] = {"count": len(vectors)}
            else:
                asked = self._vectors([query], "query", model, size, usage)[0]
                vectors = self._vectors(documents, "document", model, size, usage)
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
            if texts or "save_to" in args:
                raw = json.dumps(full, ensure_ascii=False).encode("utf-8")
                result["saved_to"] = self.outputs.save(plan, raw, "json")
            return result

        call.stage = "embedding"
        return self._finish(key, work, call)

    def _vectors(
        self, texts: list[str], kind: str, model: str, size: Any, usage: dict[str, float]
    ) -> list[list[float]]:
        vectors: list[list[float]] = []
        used: list[str] = []
        for start in range(0, len(texts), EMBED_BATCH):
            batch = texts[start : start + EMBED_BATCH]
            body: dict[str, Any] = {"model": model, "input": batch, "extra": {"input_type": kind}}
            if size:
                body["dimensions"] = size
            key = fingerprint(body)
            # Batches that were paid for survive a later batch's failure.
            if key not in self._embedded:
                payload = paid_json(self.api.post_json("/embeddings", body))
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
    if not ended:
        found = "".join(said)
        lookup = facts.get("id") and f" opengateway_generation_cost with {facts['id']} shows it."
        parts = [f"The answer broke off ({trouble or 'the stream ended early'})."]
        parts.append(f"What was produced is billed, and it was not asked again.{lookup or ''}")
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


# --- the list ----------------------------------------------------------------------------


def build(box: Toolbox) -> list[Tool]:
    image_options = {
        "prompt": _string("What the picture should show, or what to change."),
        "model": _string(
            "Default sionic-ai/flux-3-image-klein, $0.010 per image on 2026-12-26. Others: "
            "opengateway_models with use_for=image or image_edit."
        ),
        "size": _string("landscape (default), square, portrait, auto, or WIDTHxHEIGHT."),
        "quality": _choice("Only some models use it.", "auto", "low", "medium", "high"),
        "background": _choice("Only some models use it.", "auto", "transparent", "opaque"),
        "format": _choice("File format, where the model lets you choose.", "png", "jpeg", "webp"),
        "n": {
            "type": "integer",
            "minimum": 1,
            "maximum": 10,
            "description": "How many pictures; each is billed. Default 1.",
        },
        "save_to": SAVE_TO,
        "preview": PREVIEW,
    }
    question = {
        "type": "object",
        "properties": {
            "id": _string("A short name of your own for the answer."),
            "type": _choice("Kind of answer.", "yes_no", "choice", "score"),
            "question": _string("What to judge about the content."),
            "yes_means": _string("yes_no: what counts as yes. Optional."),
            "no_means": _string("yes_no: what counts as no. Optional."),
            "options": {
                "type": "array",
                "description": "choice: two or more options.",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": _string("The option."),
                        "description": _string("When it applies. Optional."),
                    },
                    "required": ["name"],
                },
            },
            "levels": {
                "type": "array",
                "items": {"type": "string"},
                "description": "score: two to ten levels in words, from low to high.",
            },
        },
        "required": ["id", "type", "question"],
    }
    return [
        Tool(
            "opengateway_chat",
            "Ask a model",
            "Send one prompt, with pictures if needed, to any language model on OpenGateway (GPT, "
            "Claude, Gemini, DeepSeek, Qwen and more) and return its answer, tokens and cost. "
            "BILLED per token to the user's OpenGateway balance. The model sees only what you "
            "pass here, not this conversation.",
            {
                "prompt": _string("The whole request, including any context the model needs."),
                "system": _string("Standing instructions for the model. Optional."),
                "model": _string(
                    f"Model ID as owner/name. Default {box.api.settings.chat_model}. "
                    "opengateway_models with use_for=chat lists them with prices."
                ),
                "images": _strings("Absolute paths of pictures the model should see.", 1, 16),
                "max_output_tokens": {"type": "integer", "minimum": 1, "description": "Optional."},
                "temperature": {"type": "number", "minimum": 0, "maximum": 2},
                "reasoning_effort": _choice(
                    "For reasoning models; which values work depends on the model.",
                    "none",
                    "minimal",
                    "low",
                    "medium",
                    "high",
                    "xhigh",
                ),  # fmt: skip
                "json": {"type": "boolean", "description": "Ask for a JSON object as the answer."},
                "save_to": SAVE_TO,
            },
            box.chat,
            required=("prompt",),
        ),
        Tool(
            "opengateway_text_to_speech",
            "Text to speech",
            "Turn text into a spoken audio file (TTS) and return its path. BILLED per character to "
            "the user's OpenGateway balance: $10 per 1M characters on 2026-12-26.",
            {
                "text": _string("The words to speak."),
                "voice": _string(
                    "sohee, ryan, aiden, serena, vivian, dylan, eric, uncle_fu or ono_anna. "
                    "Default: one that suits the text's language (sohee for Korean)."
                ),
                "language": _string("Such as Korean or English. Default Auto."),
                "speed": {"type": "number", "minimum": 0.25, "maximum": 4},
                "format": _choice("Default mp3.", "mp3", "wav", "opus", "flac"),
                "model": _string(f"Default {TTS_MODEL}."),
                "save_to": SAVE_TO,
            },
            box.speak,
            required=("text",),
        ),
        Tool(
            "opengateway_transcribe",
            "Speech to text",
            "Write down what is said in an audio or video file (STT), up to 100 MiB. BILLED per "
            "minute to the user's OpenGateway balance: $0.002 per minute on 2026-12-26.",
            {
                "audio": _string(
                    "Absolute path of the recording (mp3, m4a, wav, ogg, flac, mp4…)."
                ),
                "language": _string("Language code such as ko or en, if known."),
                "prompt": _string("Names or terms that occur in it, to spell them right."),
                "model": _string(f"Default {STT_MODEL}."),
                "save_to": SAVE_TO,
            },
            box.transcribe,
            required=("audio",),
        ),
        Tool(
            "opengateway_generate_image",
            "Generate an image",
            "Create pictures from a description and save them; returns the file paths. BILLED per "
            "image or token to the user's OpenGateway balance.",
            image_options,
            box.generate_image,
            required=("prompt",),
        ),
        Tool(
            "opengateway_edit_image",
            "Edit images",
            "Change existing pictures, or combine several, following a description. The originals "
            "stay as they are; returns the new files' paths. BILLED per image or token to the "
            "user's OpenGateway balance.",
            dict(
                images=_strings("Absolute paths of the pictures to work from.", 1, 16),
                **image_options,
            ),
            box.edit_image,
            required=("images", "prompt"),
        ),
        Tool(
            "opengateway_start_video",
            "Start a video",
            "Order a video of 4 to 15 seconds from a description, or from a first picture. BILLED "
            "per second to the user's OpenGateway balance; with MiniMax H3 on 2026-12-26 $0.038 at "
            "480p, $0.08 at 768p, $0.13 at 2K, so 6 s at 768p cost about $0.48. Tell the user the "
            "price first. Returns a job_id at once; fetch the file with opengateway_video_status.",
            {
                "prompt": _string("What happens in the video, including camera and mood."),
                "image": _string("Absolute path of a picture to start from. Optional."),
                "seconds": {
                    "type": "integer",
                    "minimum": 4,
                    "maximum": 15,
                    "description": "Length. Default 6.",
                },
                "aspect_ratio": _choice("Default 16:9.", *VIDEO_SIZES),
                "resolution": _choice("Default 768p.", "480p", "768p", "2K"),
                "model": _string(f"Default {VIDEO_MODEL}."),
                "new_take": {
                    "type": "boolean",
                    "description": "Order the very same video once more, billed again. Only when "
                    "the user asks for another take.",
                },
            },
            box.start_video,
            required=("prompt",),
        ),
        Tool(
            "opengateway_video_status",
            "Check or fetch a video",
            "See how far an ordered video is and save it when it is finished; returns the file "
            "path. FREE. Without job_id it lists the latest orders made from this computer.",
            {
                "job_id": _string("From opengateway_start_video."),
                "wait_seconds": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": 480,
                    "description": "How long to wait here for it to finish. Default 45.",
                },
                "save_to": SAVE_TO,
            },
            box.video_status,
            idempotent=True,
        ),
        Tool(
            "opengateway_decide",
            "Judge content",
            "Get quick, structured judgments instead of prose: the probability of a yes, the best "
            "of several options, or a score on a scale, for up to 64 questions at once about a "
            "text, JSON, pictures or video frames. Good for sorting, moderation and routing. "
            "BILLED per input token to the user's OpenGateway balance; very cheap.",
            {
                "content": _string("What is judged: text, or a JSON object or array as text."),
                "questions": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 64,
                    "items": question,
                    "description": "The questions.",
                },
                "images": _strings("Absolute paths of pictures to judge.", 1, 8),
                "video_frames": _strings("Absolute paths of frames, in order.", 1, 16),
                "fps": {"type": "number", "description": "Frames per second. Default 1."},
                "model": _string(
                    f"Default {DECIDE_TEXT_MODEL}, or {DECIDE_IMAGE_MODEL} with pictures. "
                    "openai/gpt-6-luna also answers these questions."
                ),
            },
            box.decide,
            required=("content", "questions"),
        ),
        Tool(
            "opengateway_embed",
            "Embed or rank texts",
            "Turn texts into vectors saved as a JSON file, or rank documents by how well they "
            "match a query. Strong for Korean. BILLED per token to the user's OpenGateway balance.",
            {
                "texts": _strings("Texts to embed; the vectors go to a file.", 1, 2048),
                "query": _string("Ranking: what to look for."),
                "documents": _strings("Ranking: the texts to rank.", 1, 2048),
                "input_type": _choice("For texts. Default document.", "document", "query"),
                "dimensions": {"type": "integer", "minimum": 1, "description": "2048 or 4096."},
                "model": _string(f"Default {EMBED_MODEL}."),
                "save_to": SAVE_TO,
            },
            box.embed,
        ),
        Tool(
            "opengateway_credits",
            "OpenGateway balance",
            "Show the balance in US dollars, credits for single models and the key's spending "
            "limits. FREE.",
            {},
            box.credits,
            read_only=True,
        ),
        Tool(
            "opengateway_models",
            "Models and prices",
            "List the models the user's key may use, with prices. FREE.",
            {
                "use_for": _choice("Only models for this job.", *ENDPOINTS),
                "search": _string("Part of a model ID, such as claude or image."),
                "whole_catalog": {
                    "type": "boolean",
                    "description": "Also list models this key may not use. Default false.",
                },
            },
            box.list_models,
            read_only=True,
        ),
        Tool(
            "opengateway_generation_cost",
            "Cost of one answer",
            "Look up what one opengateway_chat answer really cost, by the id it returned. FREE.",
            {"generation_id": _string("The id from opengateway_chat.")},
            box.generation_cost,
            required=("generation_id",),
            read_only=True,
        ),
    ]
