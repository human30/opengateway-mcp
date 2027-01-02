"""A small MCP server over stdio, with no dependencies.

It speaks both generations of the protocol: the ``initialize`` handshake (2024-11-05 to
2025-11-25) and the stateless one with ``server/discover`` (2026-07-28). Nothing in this
file knows about OpenGateway, so it can be copied into another server as it is.
"""

from __future__ import annotations

import json
import math
import sys
import threading
import time
import traceback
from typing import Any, Callable, Optional

LEGACY_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
MODERN_VERSIONS = ("2026-07-28",)
_META = "io.modelcontextprotocol/"
_HEARTBEAT_S = 10.0
_MAX_PARALLEL_CALLS = 8

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
UNSUPPORTED_PROTOCOL_VERSION = -32022


class ToolError(Exception):
    """A failure the model should read. Its text is shown as the tool's result."""


class Cancelled(Exception):
    """The client no longer wants the answer."""


class RpcError(Exception):
    def __init__(self, code: int, message: str, data: Any = None):
        super().__init__(message)
        self.code, self.message, self.data = code, message, data


class Tool:
    def __init__(
        self,
        name: str,
        title: str,
        description: str,
        properties: dict[str, Any],
        handler: Callable[[dict[str, Any], "Call"], Any],
        *,
        required: tuple = (),
        read_only: bool = False,
        idempotent: bool = False,
    ):
        self.name, self.title, self.description = name, title, description
        self.handler = handler
        self.schema: dict[str, Any] = {
            "type": "object",
            "properties": properties,
            "additionalProperties": False,
        }
        if required:
            self.schema["required"] = list(required)
        self.annotations = {
            "title": title,
            "readOnlyHint": read_only,
            "destructiveHint": False,
            "idempotentHint": idempotent or read_only,
            "openWorldHint": True,
        }

    def describe(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "title": self.title,
            "description": self.description,
            "inputSchema": self.schema,
            "annotations": self.annotations,
        }


class Call:
    """What a handler may know about the request it answers."""

    def __init__(self) -> None:
        self.cancelled = threading.Event()
        self.stage = "working"

    def check(self) -> None:
        if self.cancelled.is_set():
            raise Cancelled()

    def sleep(self, seconds: float) -> None:
        """Wait, but stop at once when the client cancels."""
        if self.cancelled.wait(max(0.0, seconds)):
            raise Cancelled()


def text(value: Any) -> dict[str, Any]:
    if not isinstance(value, str):
        value = json.dumps(value, ensure_ascii=False, separators=(", ", ": "))
    return {"type": "text", "text": value}


def _as_content(result: Any) -> list[dict[str, Any]]:
    if isinstance(result, list) and all(isinstance(x, dict) and "type" in x for x in result):
        return result
    return [text(result)]


# --- argument checks ---------------------------------------------------------------------


def _coerce(value: Any, kind: str) -> Any:
    """Accept the harmless slips models make, such as "6" for 6."""
    if isinstance(value, str) and kind in ("integer", "number", "boolean"):
        low = value.strip().lower()
        if kind == "boolean" and low in ("true", "false"):
            return low == "true"
        if kind != "boolean":
            try:
                value = float(low)
            except ValueError:
                return value
    if kind == "integer" and isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str) and kind in ("array", "object") and value.strip():
        try:
            parsed = json.loads(value)
        except ValueError:
            parsed = None
        if isinstance(parsed, (list, dict)):
            return parsed
        return [value] if kind == "array" else value
    return value


_KINDS: dict[str, Callable[[Any], bool]] = {
    "string": lambda v: isinstance(v, str),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "number": lambda v: (
        isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
    ),
    "boolean": lambda v: isinstance(v, bool),
    "array": lambda v: isinstance(v, list),
    "object": lambda v: isinstance(v, dict),
}


def check_arguments(schema: dict[str, Any], value: Any, where: str = "") -> Any:
    """Return ``value`` checked against the JSON Schema subset these tools use."""
    label = where or "arguments"
    kind = schema.get("type")
    if kind:
        value = _coerce(value, kind)
        if not _KINDS[kind](value):
            raise ToolError(f"{label} must be of type {kind}, not {type(value).__name__}.")
    if "enum" in schema and value not in schema["enum"]:
        raise ToolError(f"{label} must be one of: {', '.join(map(str, schema['enum']))}.")
    if kind in ("integer", "number"):
        if "minimum" in schema and value < schema["minimum"]:
            raise ToolError(f"{label} must be at least {schema['minimum']}.")
        if "maximum" in schema and value > schema["maximum"]:
            raise ToolError(f"{label} must be at most {schema['maximum']}.")
    if kind == "array":
        if len(value) < schema.get("minItems", 0):
            raise ToolError(f"{label} needs at least {schema['minItems']} item(s).")
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            raise ToolError(f"{label} takes at most {schema['maxItems']} item(s).")
        if "items" in schema:
            return [
                check_arguments(schema["items"], item, f"{label}[{i}]")
                for i, item in enumerate(value)
            ]
    if kind == "object" and "properties" in schema:
        known = schema["properties"]
        unknown = [k for k in value if k not in known]
        if unknown and schema.get("additionalProperties") is False:
            raise ToolError(
                f"Unknown argument(s) in {label}: {', '.join(map(str, unknown))}. "
                f"Known: {', '.join(known)}."
            )
        # A null means "left out" to many clients.
        given = {k: v for k, v in value.items() if v is not None}
        missing = [k for k in schema.get("required", ()) if k not in given]
        if missing:
            raise ToolError(f"Missing argument(s) in {label}: {', '.join(missing)}.")
        prefix = f"{where}." if where else ""
        return {
            k: check_arguments(known[k], v, prefix + k) if k in known else v
            for k, v in given.items()
        }
    return value


# --- server ------------------------------------------------------------------------------


class _Batch:
    """Collects the answers to a JSON-RPC batch, which must go out as one array."""

    def __init__(self, count: int, emit: Callable[[Any], None]):
        self._left, self._emit = count, emit
        self._answers: list[Any] = []
        self._lock = threading.Lock()

    def add(self, answer: Optional[dict[str, Any]]) -> None:
        with self._lock:
            if answer is not None:
                self._answers.append(answer)
            self._left -= 1
            done = self._left == 0
        if done and self._answers:
            self._emit(self._answers)


class Server:
    def __init__(
        self,
        name: str,
        title: str,
        version: str,
        instructions: str,
        tools: list[Tool],
        *,
        redact: Callable[[str], str] = lambda s: s,
        drain: Callable[[float], None] = lambda seconds: None,
    ):
        self.info = {"name": name, "title": title, "version": version}
        self.instructions = instructions
        self.tools = {tool.name: tool for tool in tools}
        self._redact, self._drain = redact, drain
        self._out: Any = None
        self._out_lock = threading.Lock()
        self._calls: dict[Any, Call] = {}
        self._calls_lock = threading.Lock()
        self._slots = threading.BoundedSemaphore(_MAX_PARALLEL_CALLS)

    # -- wire --

    def log(self, message: str) -> None:
        try:
            print(self._redact(f"[{self.info['name']}] {message}"), file=sys.stderr, flush=True)
        except (OSError, ValueError):
            pass

    def _emit(self, message: Any) -> None:
        data = json.dumps(message, ensure_ascii=False, separators=(",", ":"))
        data = data.encode("utf-8", "replace")  # A lone surrogate must not lose the answer.
        with self._out_lock:
            try:
                self._out.write(data + b"\n")
                self._out.flush()
            except (OSError, ValueError):
                pass  # The client is gone; its closed stdin ends the loop.

    def run(self, stdin: Any = None, stdout: Any = None) -> None:
        source = stdin or sys.stdin.buffer
        self._out = stdout or sys.stdout.buffer
        if stdout is None:
            sys.stdout = sys.stderr  # A stray print must not break the protocol.
        for line in iter(source.readline, b""):
            if not line.strip():
                continue
            try:
                message = json.loads(line.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                self._emit(_error(None, RpcError(PARSE_ERROR, "Not a JSON message")))
                continue
            self._receive(message)
        with self._calls_lock:
            for call in self._calls.values():
                call.cancelled.set()
        self._drain(10.0)

    def _receive(self, message: Any) -> None:
        if isinstance(message, list):
            if not message:
                self._emit(_error(None, RpcError(INVALID_REQUEST, "Empty batch")))
                return
            batch = _Batch(sum(1 for item in message if _wants_answer(item)), self._emit)
            for item in message:
                self._dispatch(item, batch.add)
            return
        self._dispatch(message, lambda answer: answer is not None and self._emit(answer))

    def _dispatch(self, message: Any, answer: Callable[[Optional[dict[str, Any]]], Any]) -> None:
        if not isinstance(message, dict) or not isinstance(message.get("method"), str):
            if not (isinstance(message, dict) and ("result" in message or "error" in message)):
                answer(_error(None, RpcError(INVALID_REQUEST, "Not a JSON-RPC request")))
            return
        method = message["method"]
        raw_params = message.get("params")
        if "id" not in message:
            if method == "notifications/cancelled" and isinstance(raw_params, dict):
                with self._calls_lock:
                    call = self._calls.get(_key(raw_params.get("requestId")))
                if call:
                    call.cancelled.set()
            return
        request_id = message["id"]
        # MCP takes only objects. An empty array is what some clients make of an empty object.
        if raw_params is None or raw_params == []:
            params: dict[str, Any] = {}
        elif isinstance(raw_params, dict):
            params = raw_params
        else:
            answer(_error(request_id, RpcError(INVALID_PARAMS, "params must be an object")))
            return
        try:
            modern = self._modern_version(params) or method == "server/discover"
            if method == "tools/call":
                self._start_call(request_id, params, modern, answer)
                return
            result = self._answer(method, params, modern)
        except RpcError as exc:
            answer(_error(request_id, exc))
            return
        answer(self._result(request_id, result, modern))

    # -- protocol --

    def _modern_version(self, params: dict[str, Any]) -> bool:
        meta = params.get("_meta")
        version = meta.get(_META + "protocolVersion") if isinstance(meta, dict) else None
        if version is None or version in LEGACY_VERSIONS:
            return False
        if version not in MODERN_VERSIONS:
            raise RpcError(
                UNSUPPORTED_PROTOCOL_VERSION,
                "Unsupported protocol version",
                {"supported": list(MODERN_VERSIONS), "requested": version},
            )
        return True

    def _result(self, request_id: Any, result: dict[str, Any], modern: bool) -> dict[str, Any]:
        if modern:
            result = dict(result, resultType="complete")
            result["_meta"] = {_META + "serverInfo": self.info}
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    def _answer(self, method: str, params: dict[str, Any], modern: bool) -> dict[str, Any]:
        if method == "tools/list":
            listing: dict[str, Any] = {"tools": [tool.describe() for tool in self.tools.values()]}
            if modern:
                listing.update(ttlMs=3600000, cacheScope="public")
            return listing
        if method == "server/discover":
            return {
                "supportedVersions": list(MODERN_VERSIONS),
                "capabilities": {"tools": {}},
                "instructions": self.instructions,
                "ttlMs": 3600000,
                "cacheScope": "public",
            }
        if method == "initialize" and not modern:
            asked = params.get("protocolVersion")
            return {
                "protocolVersion": asked if asked in LEGACY_VERSIONS else LEGACY_VERSIONS[0],
                "capabilities": {"tools": {}},
                "serverInfo": self.info,
                "instructions": self.instructions,
            }
        if method == "ping" and not modern:
            return {}
        raise RpcError(METHOD_NOT_FOUND, f"Method not found: {method}")

    # -- tool calls --

    def _start_call(
        self, request_id: Any, params: dict[str, Any], modern: bool, answer: Callable[..., Any]
    ) -> None:
        tool = self.tools.get(str(params.get("name")))
        if tool is None:
            raise RpcError(INVALID_PARAMS, f"Unknown tool: {params.get('name')}")
        arguments = params.get("arguments")
        meta = params.get("_meta")
        token = meta.get("progressToken") if isinstance(meta, dict) else None
        call = Call()
        with self._calls_lock:
            self._calls[_key(request_id)] = call

        def work() -> None:
            finished = threading.Event()
            if token is not None:
                threading.Thread(
                    target=self._heartbeat, args=(token, call, finished), daemon=True
                ).start()
            try:
                with self._slots:
                    result = self._run_tool(tool, arguments, call)
            finally:
                finished.set()
                with self._calls_lock:
                    self._calls.pop(_key(request_id), None)
            cancelled = result is None or call.cancelled.is_set()
            answer(None if cancelled else self._result(request_id, result, modern))

        threading.Thread(target=work, name=f"call-{tool.name}", daemon=True).start()

    def _run_tool(self, tool: Tool, arguments: Any, call: Call) -> Optional[dict[str, Any]]:
        try:
            call.check()
            checked = check_arguments(tool.schema, {} if arguments is None else arguments)
            content = _as_content(tool.handler(checked, call))
            failed = False
        except Cancelled:
            return None
        except ToolError as exc:
            content, failed = [text(str(exc))], True
        except Exception as exc:  # A bug must reach the model as an answer, not as silence.
            self.log(traceback.format_exc())
            content, failed = [text(f"Unexpected {type(exc).__name__}: {exc}")], True
        for item in content:
            if item.get("type") == "text":
                item["text"] = self._redact(item["text"])
        return {"content": content, "isError": failed}

    def _heartbeat(self, token: Any, call: Call, finished: threading.Event) -> None:
        started = time.monotonic()
        while not finished.wait(_HEARTBEAT_S) and not call.cancelled.is_set():
            seconds = int(time.monotonic() - started)
            self._emit(
                {
                    "jsonrpc": "2.0",
                    "method": "notifications/progress",
                    "params": {
                        "progressToken": token,
                        "progress": seconds,
                        "message": f"{call.stage} ({seconds} s)",
                    },
                }
            )


def _wants_answer(message: Any) -> bool:
    if not isinstance(message, dict) or not isinstance(message.get("method"), str):
        return not (isinstance(message, dict) and ("result" in message or "error" in message))
    return "id" in message


def _key(request_id: Any) -> Any:
    return (type(request_id).__name__, str(request_id))


def _error(request_id: Any, exc: RpcError) -> dict[str, Any]:
    error: dict[str, Any] = {"code": exc.code, "message": exc.message}
    if exc.data is not None:
        error["data"] = exc.data
    return {"jsonrpc": "2.0", "id": request_id, "error": error}
