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
    server.log(f"ready, version {__version__}, results go to {settings.output_dir}")
    try:
        server.run()
    except KeyboardInterrupt:
        pass
