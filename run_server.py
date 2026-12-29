#!/usr/bin/env python3
"""Launcher for MCP clients that cannot set a working directory.

Usage:
    python run_server.py serve --config C:\\path\\to\\config.json
    python run_server.py doctor --config C:\\path\\to\\config.json
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from vm_command_mcp.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
