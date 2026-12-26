"""The official MCP SDK as the client. Skipped where that package isn't installed."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest

from fake_gateway import KEY, Gateway
from stdio_client import SERVER

try:
    from mcp import StdioServerParameters
    from mcp.client.client import Client
except ImportError:
    Client = None


@unittest.skipUnless(Client, "the mcp package is not installed")
class OfficialClientTest(unittest.TestCase):
    def test_both_generations_of_the_protocol(self):
        gateway = Gateway()
        self.addCleanup(gateway.close)
        with tempfile.TemporaryDirectory() as folder:
            server = StdioServerParameters(
                command=sys.executable,
                args=[SERVER],
                env={
                    "PATH": os.environ.get("PATH", ""),
                    "OPENGATEWAY_API_KEY": KEY,
                    "OPENGATEWAY_BASE_URL": gateway.url,
                    "PLUGIN_DATA": folder,
                },
            )

            async def use(mode):
                async with Client(server, mode=mode) as client:
                    tools = (await client.list_tools()).tools
                    answer = await client.call_tool("opengateway_chat", {"prompt": "hi"})
                    return client.protocol_version, len(tools), answer

            for mode, version in (("auto", "2026-07-28"), ("legacy", "2025-11-25")):
                with self.subTest(mode):
                    spoken, count, answer = asyncio.run(asyncio.wait_for(use(mode), 30))
                    self.assertEqual((spoken, count), (version, 12))
                    self.assertEqual(answer.content[0].text, "You said: hi")
                    self.assertEqual(json.loads(answer.content[1].text)["finish"], "stop")


if __name__ == "__main__":
    unittest.main()
