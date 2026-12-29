"""Puts the server together."""

from __future__ import annotations

import os

from . import __version__
from .api import Api, Settings
from .mcp_stdio import Server
from .tools import Toolbox, build

INSTRUCTIONS = """\
OpenGateway tools: chat with many models, text to speech, transcription, images, video, \
judgments, embeddings, balance and prices. Everything runs on the user's own OpenGateway balance.
- Tools marked BILLED spend money. Tell the user the price before a video or a large batch.
- After an error or a timeout, read the message before trying again: a request may already have \
been billed. Results are also kept in the outputs folder.
- Files go in and out as absolute paths on this computer. Pass save_to to put results in the \
user's workspace.
- Video takes minutes: opengateway_start_video returns a job_id, opengateway_video_status \
fetches the file. Never start the same video twice.
- opengateway_chat can search the web (web_search) and read text files (files). If a model is blocked \
another one answers; when the result holds instead_of, tell the user which.
- opengateway_chat asks several models at once with models, to compare them. To go on with an \
earlier chat, pass its conversation value instead of repeating what was said.
- Any paid tool with estimate_only returns the price and sends nothing.
- There is no live voice or realtime model on OpenGateway."""


def main() -> None:
    settings = Settings(os.environ)
    box = Toolbox(Api(settings))
    server = Server(
        "opengateway",
        "OpenGateway",
        __version__,
        INSTRUCTIONS,
        build(box),
        redact=settings.redact,
        drain=box.paid.drain,
    )
    box.talks.forget_old()
    server.log(f"ready, version {__version__}, results go to {settings.output_dir}")
    try:
        server.run()
    except KeyboardInterrupt:
        pass


def main_http(argv=None) -> None:
    """Hosted mode: Streamable HTTP, bring-your-own-key, no server key."""
    import argparse

    from .mcp_http import serve

    parser = argparse.ArgumentParser(description="OpenGateway MCP, hosted (BYOK) over HTTP")
    parser.add_argument("--http", action="store_true", help="serve HTTP instead of stdio")
    parser.add_argument("--host", default=os.environ.get("OPENGATEWAY_HTTP_HOST", "127.0.0.1"))
    parser.add_argument(
        "--port", type=int, default=int(os.environ.get("OPENGATEWAY_HTTP_PORT", "8317"))
    )
    args = parser.parse_args(argv)
    env = dict(os.environ)
    env.pop("OPENGATEWAY_API_KEY", None)  # hosted mode never uses a server-side key
    serve(args.host, args.port, env)
