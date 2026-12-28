"""Settings, requests and prices of OpenGateway."""

from __future__ import annotations

import json
import os
import re
import threading
import time
from collections.abc import Mapping
from typing import Any, Optional
from urllib.parse import urlencode, urlparse

from . import __version__
from .mcp_stdio import Call, ToolError
from .web import NoAnswer, NotSent, Reply, is_local, send

DEFAULT_BASE_URL = "https://apis.opengateway.ai/v1"
CATALOG_TTL_S = 300.0
FREE_TIMEOUT_S = 30.0
# Shorter than the 600 s that mcp_config.json gives a call, so the reason reaches the model.
PAID_TIMEOUT_S = 540.0
ATTEMPTS = 3

# The public catalog says 0 for models that are billed per unit, so these come from their own
# pages on opengateway.ai/models, read on the date below.
UNIT_PRICES_DATE = "2026-12-26"
UNIT_PRICES = {
    "sionic-ai/qwen3-tts-1.7b": "$10 per 1M characters",
    "sionic-ai/qwen3-asr-1.7b": "$0.002 per minute of audio",
    "sionic-ai/flux-3-image-klein": "$0.010 per image",
    "sionic-ai/sensenova-u1.6": "$0.030 per image",
}

NO_KEY = (
    "No OpenGateway API key is set. In Antigravity, turn on the OpenGateway plugin under "
    "Plugins > Installed and enter the key in the dialog that opens. In other clients, set "
    "OPENGATEWAY_API_KEY in this server's env. Don't paste the key into the chat."
)
NO_KEY_HOSTED = (
    "This hosted server holds no OpenGateway key of its own. Send your own key as "
    "'Authorization: Bearer <key>' (or 'X-OpenGateway-Key: <key>') on the MCP request. "
    "Everything is billed to that key's balance."
)
_HINTS = {
    "invalid_api_key": "The key is wrong, disabled or deleted; the user must enter a valid one.",
    "model_access_denied": "This key may not use that model; the user can allow it in the "
    "OpenGateway console, or choose one from opengateway_models.",
    "model_not_found": "Copy an exact ID from opengateway_models.",
    "unsupported_endpoint": "Choose a model for this job with opengateway_models.",
    "insufficient_balance": "The balance is used up; opengateway_credits shows it.",
    "budget_exceeded": "A spending limit of this key or team is reached; opengateway_credits "
    "shows when it resets.",
}


class Settings:
    def __init__(
        self,
        env: Mapping[str, str],
        *,
        key: Optional[str] = None,
        hosted: bool = False,
        base_url: Optional[str] = None,
    ):
        def read(name: str) -> str:
            value = (env.get(name) or "").strip()
            return "" if value.startswith("${") else value  # A variable nobody filled in.

        # Hosted mode is bring-your-own-key: the key comes from the request, never from
        # this server's env or files, and the API address is pinned to OpenGateway.
        self.hosted = hosted
        self.key = (key or "").strip() if hosted else read("OPENGATEWAY_API_KEY")
        if hosted:
            self.base_url = _base_url(base_url or "")
        else:
            self.base_url = _base_url(read("OPENGATEWAY_BASE_URL"))
        home = os.path.expanduser("~")
        self.data_dir = read("PLUGIN_DATA") or os.path.join(home, ".opengateway-mcp")
        output = read("OPENGATEWAY_OUTPUT_DIR")
        self.output_dir = os.path.abspath(
            os.path.expanduser(output or os.path.join(self.data_dir, "outputs"))
        )
        self.chat_model = read("OPENGATEWAY_CHAT_MODEL") or "deepseek/deepseek-v4.1-flash-eco"
        self.image_model = read("OPENGATEWAY_IMAGE_MODEL") or "sionic-ai/flux-3-image-klein"

    def redact(self, value: str) -> str:
        return value.replace(self.key, "[API key]") if self.key else value


def _base_url(raw: str) -> str:
    url = raw.rstrip("/")
    if not url:
        return DEFAULT_BASE_URL
    parsed = urlparse(url)
    return f"{url}/v1" if parsed.path in ("", "/") else url


class Api:
    def __init__(self, settings: Settings):
        self.settings = settings
        self._catalogs: dict[bool, tuple[float, list[dict[str, Any]]]] = {}
        self._lock = threading.Lock()

    # -- requests --

    def headers(self, *, auth: bool = True, content_type: str = "") -> dict[str, str]:
        parsed = urlparse(self.settings.base_url)
        if parsed.scheme != "https" and not is_local(parsed.hostname):
            raise ToolError("OPENGATEWAY_BASE_URL must start with https://, so the key stays safe.")
        headers = {"Accept": "*/*", "User-Agent": f"opengateway-mcp/{__version__}"}
        if auth:
            if not self.settings.key:
                raise ToolError(NO_KEY_HOSTED if self.settings.hosted else NO_KEY)
            if not re.fullmatch(r"[\x21-\x7e]+", self.settings.key):
                raise ToolError("The OpenGateway API key has a space or an odd character in it.")
            headers["Authorization"] = f"Bearer {self.settings.key}"
        if content_type:
            headers["Content-Type"] = content_type
        return headers

    def get(self, path: str, query: Optional[dict[str, str]] = None, *, auth: bool = True) -> Reply:
        """A free, read-only request. The caller handles the status."""
        url = self.settings.base_url + path + (f"?{urlencode(query)}" if query else "")
        try:
            return send("GET", url, headers=self.headers(auth=auth), timeout=FREE_TIMEOUT_S)
        except (NotSent, NoAnswer) as exc:
            raise ToolError(f"OpenGateway could not be reached: {exc}.") from None

    def post_paid(
        self,
        path: str,
        body: bytes,
        content_type: str,
        stop: Optional[threading.Event] = None,
    ) -> Reply:
        """Send a billable request and return its 2xx answer.

        It goes out again only after an answer that says it was turned away before it started.
        """
        headers = self.headers(content_type=content_type)
        for attempt in range(1, ATTEMPTS + 1):
            if stop is not None and stop.is_set():
                raise CancelledBeforeSend("Cancelled before sending the next paid request.")
            try:
                reply = send(
                    "POST",
                    f"{self.settings.base_url}{path}",
                    headers=headers,
                    body=body,
                    timeout=PAID_TIMEOUT_S,
                )
            except NotSent as exc:
                raise NotBilled(
                    f"OpenGateway could not be reached: {exc}. Nothing was sent or billed."
                ) from None
            except NoAnswer as exc:
                raise Unanswered(str(exc)) from None
            if 200 <= reply.status < 300:
                return reply
            with reply:
                code, message = read_error(reply)
                if attempt == ATTEMPTS or not _turned_away(reply.status, code):
                    raise self.failure(reply.status, code, message)
                wait = _retry_after(reply, float(attempt), 10.0)
            if stop is not None:
                stop.wait(wait)
            else:
                time.sleep(wait)
        raise AssertionError("unreachable")

    def post_json(
        self, path: str, body: dict[str, Any], stop: Optional[threading.Event] = None
    ) -> Reply:
        return self.post_paid(path, json.dumps(body).encode("utf-8"), "application/json", stop)

    def failure(self, status: int, code: str, message: str, *, paid: bool = True) -> "HttpFailure":
        said = f"OpenGateway answered HTTP {status}{f' ({code})' if code else ''}: {message}"
        parts = [said.rstrip(".") + "."]
        if code in _HINTS:
            parts.append(_HINTS[code])
        rejected = status in (400, 401, 402, 403, 404, 405, 413, 415, 422)
        doubt = paid and not rejected and not _turned_away(status, code)
        if doubt:
            parts.append(MAYBE_BILLED)
        return HttpFailure(" ".join(parts), status, code, doubt)

    # -- catalog --

    def models(self, *, public: bool = False) -> list[dict[str, Any]]:
        """The models this key may use, or the whole public catalog, cached for five minutes."""
        public = public or not self.settings.key
        with self._lock:
            cached = self._catalogs.get(public)
        if cached and time.monotonic() - cached[0] < CATALOG_TTL_S:
            return cached[1]
        with self.get("/models", auth=not public) as reply:
            if reply.status != 200:
                raise self.failure(reply.status, *read_error(reply), paid=False)
            payload = _json(reply)
        items = payload.get("data") if isinstance(payload, dict) else None
        models = [m for m in items or [] if isinstance(m, dict) and m.get("id")]
        with self._lock:
            self._catalogs[public] = (time.monotonic(), models)
        return models

    def find_model(self, model: str) -> dict[str, Any]:
        """The catalog entry, or ``{}`` when the catalog can't be read or doesn't list it."""
        try:
            return next((m for m in self.models() if m["id"] == model), {})
        except ToolError:
            return {}


MAYBE_BILLED = (
    "It was not sent again, because it may already have been billed. Tell the user before "
    "repeating it; opengateway_credits shows the balance."
)


class NotBilled(ToolError):
    """No paid request left this process, or every attempt was clearly refused."""


class CancelledBeforeSend(NotBilled):
    """All waiting callers cancelled before sending a paid attempt."""

    cancelled = True


class HttpFailure(ToolError):
    def __init__(self, message: str, status: int, code: str, maybe_billed: bool):
        super().__init__(message)
        self.status, self.code, self.maybe_billed = status, code, maybe_billed


class Unanswered(ToolError):
    """A billable request went out and no complete answer came back."""

    def __init__(self, reason: str):
        super().__init__(f"OpenGateway's answer never arrived in full ({reason}). {MAYBE_BILLED}")


def _json(reply: Reply) -> Any:
    try:
        return reply.json()
    except NoAnswer as exc:
        raise ToolError(f"OpenGateway's answer could not be read: {exc}.") from None


def paid_json(reply: Reply) -> dict[str, Any]:
    try:
        with reply:
            payload = reply.json()
    except (NoAnswer, ToolError) as exc:
        raise Unanswered(str(exc)) from None
    if not isinstance(payload, dict) or payload.get("error") is not None:
        raise Unanswered("the answer contained an error or had an unexpected form")
    return payload


def paid_bytes(reply: Reply, max_bytes: int) -> bytes:
    try:
        with reply:
            return reply.read(max_bytes)
    except (NoAnswer, ToolError) as exc:
        raise Unanswered(str(exc)) from None


def read_error(reply: Reply) -> tuple[str, str]:
    """``(code, message)`` of an error answer, whatever its form."""
    try:
        raw = reply.read(1024 * 1024)
    except (NoAnswer, ToolError):
        raw = b""
    body = raw.decode("utf-8", "replace").strip()
    try:
        payload = json.loads(body)
    except ValueError:
        # An HTML page from a proxy in between says nothing useful.
        return "", "no explanation" if body.startswith("<") or not body else body[:400]
    error = payload.get("error") if isinstance(payload, dict) else None
    if isinstance(error, dict):
        return (
            str(error.get("code") or error.get("type") or "").strip(),
            str(error.get("message") or "no explanation").strip()[:400],
        )
    return "", str(error or body)[:400]


def _turned_away(status: int, code: str) -> bool:
    """True for the answers that OpenGateway documents as "rejected before it started"."""
    return (
        (status == 529 and code == "overloaded")
        or (status == 429 and code == "concurrency_limit_exceeded")
        or (status == 503 and code == "budget_unavailable")
    )


def _retry_after(reply: Reply, default: float, cap: float) -> float:
    try:
        return min(cap, max(default, float(reply.headers.get("Retry-After") or "")))
    except (TypeError, ValueError):
        return default


def get_settled(api: Api, generation_id: str, call: Call) -> dict[str, Any]:
    """The ledger entry of a generation, waiting briefly while it is not recorded yet."""
    for attempt in range(4):
        with api.get("/generation", {"id": generation_id}) as reply:
            if reply.status == 200:
                payload = _json(reply)
                data = payload.get("data") if isinstance(payload, dict) else None
                return data if isinstance(data, dict) else {"answer": payload}
            code, message = read_error(reply)
            pending = reply.status == 404 and code in ("generation_pending", "generation_not_found")
            if not pending or attempt == 3:
                raise api.failure(reply.status, code, message, paid=False)
            wait = _retry_after(reply, 2.0, 10.0)
        call.sleep(wait)
    raise AssertionError("unreachable")


# --- prices ------------------------------------------------------------------------------


def _dollars(value: float) -> str:
    return f"${value:.4f}".rstrip("0").rstrip(".") if value < 1 else f"${value:.2f}"


def _number(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def price_text(model: dict[str, Any]) -> str:
    """One line on what a catalog model costs."""
    model_id = str(model.get("id") or "")
    pricing = model.get("pricing")
    pricing = pricing if isinstance(pricing, dict) else {}
    seconds = pricing.get("video_per_second")
    if isinstance(seconds, dict) and seconds:
        return ", ".join(
            f"{_dollars(_number(price))} per second at {size}" for size, price in seconds.items()
        )
    prompt, completion = _number(pricing.get("prompt")), _number(pricing.get("completion"))
    if prompt or completion:
        text = f"{_dollars(prompt * 1e6)} in"
        text += f", {_dollars(completion * 1e6)} out" if completion else ""
        discount = pricing.get("discount_percent")
        return f"{text} per 1M tokens" + (f" ({discount}% off included)" if discount else "")
    if model_id in UNIT_PRICES:
        return f"{UNIT_PRICES[model_id]} (its page on {UNIT_PRICES_DATE})"
    return f"not in the catalog; see https://opengateway.ai/models/{model_id}"
