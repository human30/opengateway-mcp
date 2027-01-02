"""The tool definitions as the hosted servers publish them.

Both hosted servers, the Python one (mcp_http.py) and the Worker (worker/build_tools.py), read
and write no files for the caller and keep no chats, so the arguments for that are left out and
the texts say how things go in and out there. What only one of them does differently is below.
"""

from __future__ import annotations

import copy
from typing import Any

from .mcp_stdio import Tool

HTTP, WORKER = "http", "worker"  # The Python server and the Cloudflare Worker.
WORKER_MAX_WAIT_S = 120
ONLY_LOCAL = ("save_to", "preview", "files", "conversation")
_WORDS = (
    ("Absolute paths of", "Base64 data URLs of"),
    ("Absolute path of", "Base64 data URL of"),
    ("can search the web and read text files, ask several models at once (models) and carry on an "
     "earlier chat (conversation).", "can search the web and ask several models at once (models). "
     "This server keeps no conversations: to go on with one, put what was said before into the "
     "prompt."),
    ("(TTS) and return its path", "(TTS) and return it"),
    ("description and save them; returns the file paths", "description and return them"),
    ("returns the new files' paths", "returns the new ones"),
    ("save it when it is finished; returns the file path.", "fetch it when it is finished."),
    ("; the vectors go to a file", ""),
    ("vectors saved as a JSON file", "vectors"),
)  # fmt: skip
# What fits into a request differs (MAX_BODY of each server, as base64), and only the Python
# server keeps a list of orders.
WORDS = {
    HTTP: _WORDS + (
        ("(STT), up to 100 MiB", "(STT), up to about 45 MB"),
        ("orders made from this computer", "orders made with this key on this server"),
    ),
    WORKER: _WORDS + (
        ("(STT), up to 100 MiB", "(STT), up to about 30 MB"),
        (" Without job_id it lists the latest orders made from this computer.", ""),
    ),
}  # fmt: skip


def hosted_tools(tools: list[Tool], server: str) -> list[Tool]:
    """Copies of ``tools`` as ``server``, which is ``HTTP`` or ``WORKER``, publishes them."""
    return [_hosted(tool, server) for tool in tools]


def _hosted(tool: Tool, server: str) -> Tool:
    tool = copy.copy(tool)
    tool.description = _reword(tool.description, WORDS[server])
    tool.schema = _reword(tool.schema, WORDS[server])
    options = tool.schema["properties"]
    for name in ONLY_LOCAL:
        options.pop(name, None)
    if server == WORKER and tool.name == "opengateway_video_status":
        # It has no list of orders to fall back on, and a request may not stay open for long.
        options["wait_seconds"]["maximum"] = WORKER_MAX_WAIT_S
        tool.schema["required"] = ["job_id"]
    return tool


def _reword(value: Any, words: tuple[tuple[str, str], ...]) -> Any:
    """A deep copy of ``value`` with its texts changed."""
    if isinstance(value, dict):
        return {key: _reword(item, words) for key, item in value.items()}
    if isinstance(value, list):
        return [_reword(item, words) for item in value]
    for local, hosted in words if isinstance(value, str) else ():
        value = value.replace(local, hosted)
    return value
