#!/usr/bin/env python3
"""Starts the OpenGateway MCP server on stdin and stdout."""

import sys

if sys.version_info < (3, 9):
    sys.exit("opengateway-mcp needs Python 3.9 or newer.")
sys.dont_write_bytecode = True  # Antigravity keeps installed plugins read-only.

from opengateway_mcp.app import main

if __name__ == "__main__":
    main()
