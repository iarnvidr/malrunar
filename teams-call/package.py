#!/usr/bin/env python3
"""Build the deterministic Firefox add-on (xpi) from extension/ and check the native-host manifest against it."""
import argparse
import json
from pathlib import Path
import zipfile

EXTENSION_ID = "teams-call-bridge@malrunar.invalid"
HOST_NAME = "malrunar_teams_call"
HOST_PATH = "/opt/malrunar/teams-call/native-host.py"


def package(source, output):
    """Write teams-call.xpi into the directory `output` from the component directory `source`."""
    source, output = Path(source), Path(output)
    extension = source / "extension"
    manifest = json.loads((extension / "manifest.json").read_text())
    if manifest["browser_specific_settings"]["gecko"]["id"] != EXTENSION_ID:
        raise ValueError("Teams add-on identity differs from its native host")
    host = json.loads((source / "share" / (HOST_NAME + ".json")).read_text())
    if (host.get("name") != HOST_NAME or host.get("allowed_extensions") != [EXTENSION_ID]
            or host.get("path") != HOST_PATH or host.get("type") != "stdio"):
        raise ValueError("Unsafe Teams native host manifest")
    output.mkdir(parents=True, exist_ok=True)
    target = output / "teams-call.xpi"
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(extension.iterdir()):
            if path.suffix not in {".js", ".json"} or path.name.startswith("test") or path.is_symlink():
                raise ValueError("Unexpected Teams add-on build input: " + path.name)
            entry = zipfile.ZipInfo(path.name, date_time=(1980, 1, 1, 0, 0, 0))
            entry.compress_type = zipfile.ZIP_DEFLATED
            entry.external_attr = 0o100644 << 16
            archive.writestr(entry, path.read_bytes())
    target.chmod(0o644)
    return target


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    package(args.source, args.output)
