#!/usr/bin/env python3
"""Starts the OpenGateway MCP server.

Default: stdio, for local clients, key from OPENGATEWAY_API_KEY.
With --http: Streamable HTTP for public hosting, bring-your-own-key; the
server holds no key and keyless tool calls are rejected.
"""

import sys

if sys.version_info < (3, 9):
    sys.exit("opengateway-mcp needs Python 3.9 or newer.")
sys.dont_write_bytecode = True  # Antigravity keeps installed plugins read-only.

from opengateway_mcp.app import main, main_http

if __name__ == "__main__":
    if "--http" in sys.argv[1:]:
        main_http(sys.argv[1:])
    else:
        main()
