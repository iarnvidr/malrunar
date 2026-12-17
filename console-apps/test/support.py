"""Puts the component's modules and the stand-in host modules on sys.path (import this first).

The component's code is the folder above this one in a checkout, and MALRUNAR_CONSOLE_APPS_CODE
(default: that folder) elsewhere, as the smoke test runs it against /opt/malrunar/console-apps.
"""
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
CODE = Path(os.environ.get("MALRUNAR_CONSOLE_APPS_CODE") or HERE.parent)
for folder in (HERE / "fakehost", CODE):
    if str(folder) not in sys.path:
        sys.path.insert(0, str(folder))
sys.dont_write_bytecode = True
