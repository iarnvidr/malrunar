#!/usr/bin/env python3
"""Test helper: the fake MCP server plus a helper process in the same process group (like a browser a package started)."""
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fake_mcp_server  # noqa: E402

helper = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])
with open(os.environ['GRANDCHILD_PID_FILE'], 'w', encoding='ascii') as handle:
    handle.write(str(helper.pid))
fake_mcp_server.main()
