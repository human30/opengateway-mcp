"""One chat request: who may answer it, how it is sent and how the streamed answer is read."""

from __future__ import annotations

import json
import re
import threading
from collections.abc import Iterator
from typing import Any, Optional

from .api import CHAT_FALLBACKS, CHAT_MODEL, SEARCH_PRICES, Api, HttpFailure, cached_tokens
from .mcp_stdio import ToolError
from .web import NoAnswer, Reply

INLINE_CHARS = 30_000  # Longer answers go to a file, so they don't flood the conversation.
# OpenGateway's pages name the search tool in two ways.
SEARCH_TOOLS = ["web_search", "web_search_preview"]


def line_up(
    api: Api, model: str, chosen: Optional[list[str]], search: bool
) -> tuple[list[str], bool]:
    """The asked model with those that may stand in for it, and whether they need /responses."""
    wanted = api.settings.chat_fallbacks if chosen is None else chosen
    if wanted is None:
        # Nobody chose these, so none of them may search at a price that isn't known here.
        wanted = [m for m in CHAT_FALLBACKS if m in SEARCH_PRICES or not search]
    spare = [] if "none" in wanted else [m for m in dict.fromkeys(wanted) if m != model]
    try:
        serves = {
            entry["id"]: set(entry.get("endpoints") or [])
            for entry in api.models()
            if str(entry.get("status")).lower() != "retired"
        }
    except ToolError:
        return [model, *spare], search
    # Asked for on the wrong endpoint, a model would be passed over though nothing blocks it.
    own = serves.get(model) or {"chat_completions"}
    only_responses = "chat_completions" not in own and "responses" in own
    endpoint = "responses" if search or only_responses else "chat_completions"
    unfit = [m for m in spare if endpoint not in serves.get(m, ())]
    if unfit and chosen is not None:
        raise ToolError(
            f"{unfit[0]} can't stand in here: this key can't use it, or it isn't on /{endpoint} "
            f"like {model}. Nothing was sent. Pick another with opengateway_models."
        )
    return [model, *(m for m in spare if m not in unfit)], endpoint == "responses"


def ask(
    api: Api,
    args: dict[str, Any],
    turns: list[dict[str, Any]],
    line: list[str],
    responses: bool,
    stop: threading.Event,
) -> dict[str, Any]:
    """The answer of the first model in ``line`` that isn't blocked.

    ``turns`` hold ``prompt``, ``images`` and, but for the last one, the ``answer``.
    Once a model was tried, OpenGateway itself goes on to the next one. What is sent again here
    was refused before any model started, so nothing is paid twice.
    """
    asked = line[0]
    search = args.get("web_search") is True
    tools = names = SEARCH_TOOLS if search else [""]
    while True:
        try:
            path, body = _request(args, turns, line, responses, tools[0])
            facts = _read(api.post_json(path, body, stop))
            break
        except HttpFailure as exc:
            if exc.maybe_billed:
                raise
            no_search = search and exc.status in (400, 422)
            no_search = no_search and bool(re.search("tool|search", exc.said, re.IGNORECASE))
            if exc.code == "unsupported_endpoint" and not responses:
                responses = True
            elif no_search and tools[1:]:
                tools = tools[1:]
            elif line[1:] and (no_search or _is_blocked(exc, api, line[0])):
                line, tools = line[1:], names
            else:
                raise
    model = _who_answered(str(facts.get("model") or ""), line)
    facts["model"] = model or facts.get("model") or line[0]
    if model and model != asked:
        facts["instead_of"] = asked
    return facts


def _is_blocked(exc: HttpFailure, api: Api, model: str) -> bool:
    """Whether ``model`` was refused before it started, for a reason that another may not have."""
    if exc.code == "model_not_found":  # A mistyped model has to stay an error.
        return model == CHAT_MODEL or bool(api.find_model(model))
    return exc.code in (
        "model_access_denied",
        "unsupported_endpoint",
        "concurrency_limit_exceeded",
        "overloaded",
    )


def _who_answered(said: str, line: list[str]) -> str:
    """The model in ``line`` that an answer names, with or without its maker and its date."""
    name = re.sub(r"-20\d\d-?\d\d-?\d\d$", "", said.split("/")[-1])
    return next((model for model in line if name == model.split("/")[-1]), "")


def _request(
    args: dict[str, Any],
    turns: list[dict[str, Any]],
    line: list[str],
    use_responses: bool,
    search_tool: str,
) -> tuple[str, dict[str, Any]]:
    body: dict[str, Any] = {"model": line[0], "stream": True}
    if line[1:]:
        body["extra"] = {"fallbacks": line[1:]}
    if args.get("temperature") is not None:
        body["temperature"] = args["temperature"]
    limit, effort = args.get("max_output_tokens"), args.get("reasoning_effort")
    if use_responses:
        body["input"] = []
        for turn in turns:
            parts = [{"type": "input_image", "image_url": url} for url in turn["images"]]
            parts.append({"type": "input_text", "text": turn["prompt"]})
            body["input"].append({"type": "message", "role": "user", "content": parts})
            if "answer" in turn:
                parts = [{"type": "output_text", "text": turn["answer"]}]
                body["input"].append({"type": "message", "role": "assistant", "content": parts})
        if args.get("system"):
            body["instructions"] = args["system"]
        if limit:
            body["max_output_tokens"] = limit
        if effort:
            body["reasoning"] = {"effort": effort}
        if args.get("json"):
            body["text"] = {"format": {"type": "json_object"}}
        if search_tool:
            # Without "required" the model may answer from memory and make up addresses.
            body.update(tools=[{"type": search_tool}], tool_choice="required")
        return "/responses", body
    body["messages"] = []
    if args.get("system"):
        body["messages"].append({"role": "system", "content": args["system"]})
    for turn in turns:
        content: Any = turn["prompt"]
        if turn["images"]:
            content = [{"type": "image_url", "image_url": {"url": url}} for url in turn["images"]]
            content.append({"type": "text", "text": turn["prompt"]})
        body["messages"].append({"role": "user", "content": content})
        if "answer" in turn:
            body["messages"].append({"role": "assistant", "content": turn["answer"]})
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


def _read(reply: Reply) -> dict[str, Any]:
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
    if cached_tokens(usage) is not None:
        facts["tokens_cached"] = cached_tokens(usage)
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
    output = [item for item in response.get("output") or [] if isinstance(item, dict)]
    parts = [part for item in output for part in item.get("content") or []]
    parts = [p for p in parts if isinstance(p, dict) and p.get("type") == "output_text"]
    if not said:
        said += [str(part.get("text") or "") for part in parts]
    links = [note.get("url") for p in parts for note in p.get("annotations") or [] if note]
    if any(links):
        facts["sources"] = list(dict.fromkeys(filter(None, links)))
    searches = sum(1 for item in output if item.get("type") == "web_search_call")
    if searches:
        facts["searches"] = searches
    return True
