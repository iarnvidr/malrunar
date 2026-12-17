#!/usr/bin/env python3
"""Writes (or, with --check, verifies) manifest.json: every module of the component with its sha256 and the
version of the host-module interface it needs (console_apps_host.INTERFACE_VERSION, README "Host interface").

    python3 console-apps/scripts/manifest.py [--check]
"""
import hashlib
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MODULES = ("flectar.py", "flectar_jmap.py", "flectar_caldav.py", "flectar_mirror.py", "rteams.py", "bundle_serve.py",
           "console_apps_host.py", "cache_mcp.py", "flectar_files.py")


def build():
    version = re.search(r"^VERSION=(\S+)$", (ROOT / "pins.env").read_text(), re.M).group(1)
    interface = int(re.search(r"^INTERFACE_VERSION = (\d+)$", (ROOT / "console_apps_host.py").read_text(), re.M).group(1))
    files = [{"name": name, "sha256": hashlib.sha256((ROOT / name).read_bytes()).hexdigest(), "hostInterface": interface}
             for name in MODULES]
    return {"component": "console-apps", "version": version, "hostInterface": interface, "files": files}


def main(argv):
    text = json.dumps(build(), indent=2) + "\n"
    path = ROOT / "manifest.json"
    if "--check" in argv:
        if not path.is_file() or path.read_text() != text:
            print("manifest.json is out of date: run console-apps/scripts/manifest.py", file=sys.stderr)
            return 1
        return 0
    path.write_text(text)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
