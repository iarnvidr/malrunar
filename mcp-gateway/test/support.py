"""Puts the component's modules and the test helpers on sys.path (import this first).

The component's code is the folder above this one in a checkout, and MALRUNAR_MCP_GATEWAY_CODE
(default: that folder) elsewhere, as the smoke test runs it against /opt/malrunar/mcp-gateway.
"""
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
CODE = Path(os.environ.get('MALRUNAR_MCP_GATEWAY_CODE') or HERE.parent)
for folder in (HERE, CODE):
    if str(folder) not in sys.path:
        sys.path.insert(0, str(folder))
sys.dont_write_bytecode = True
