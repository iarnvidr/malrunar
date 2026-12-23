#!/usr/bin/env python3
"""Apply the optional consumer patchset to YOUR copy of the thunderbird-mcp component, at your image build.

  python3 /opt/malrunar/thunderbird-mcp/consumer/apply.py

The published add-on and bridge stay as they are; this rewrites the copy in your layer:
  * patches/console-send-token.patch       a second token that may only send (for a web console's Send button)
  * patches/attachment-sensitive-roots.patch  the profile in use and the connection directory are never attachable
  * mail_fields.py + mail-fields.js        extra message fields, getThread and listFolderMessages
and, when MALRUNAR_THUNDERBIRD_MCP_POLICY_FILE is set, merges your Thunderbird policy file into
distribution/policies.json with the add-on's install_url pointing at the patched XPI.

Every hunk and anchor must match exactly once or nothing is written. Exit status 78: a setting or the image
cannot do what was asked. Settings are listed in ../README.md, "Consumer patchset".
"""
import json
import os
import re
import sys
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import mail_fields  # noqa: E402

PREFIX = "MALRUNAR_THUNDERBIRD_MCP_"
ADDON_ID = "thunderbird-mcp@tkasperczyk.dev"
PATCHES = ("console-send-token.patch", "attachment-sensitive-roots.patch")
# The fourth component of the patched add-on's version starts here, above every unpatched build, because a profile
# only replaces an installed add-on with a higher version.
VERSION_FLOOR = 2000000
EX_CONFIG = 78


class ConfigError(Exception):
    pass


def apply_patch(text, patch):
    """Apply unified hunks by exact context (line numbers are ignored); refuse missing or ambiguous context."""
    lines = patch.splitlines(keepends=True)
    i = hunks = 0
    while i < len(lines):
        if not lines[i].startswith("@@"):
            i += 1
            continue
        i += 1
        hunks += 1
        old, new = [], []
        while i < len(lines) and not lines[i].startswith(("@@", "diff --git")):
            line = lines[i]
            if line.startswith((" ", "-")):
                old.append(line[1:])
            if line.startswith((" ", "+")):
                new.append(line[1:])
            i += 1
        before = "".join(old)
        if not before or text.count(before) != 1:
            raise ValueError("patch context missing or ambiguous (was the patchset already applied?)")
        text = text.replace(before, "".join(new), 1)
    if not hunks:
        raise ValueError("patch contains no hunks")
    return text


def patch_sections(text):
    sections = {}
    for block in text.split("diff --git ")[1:]:
        header, _, body = block.partition("\n")
        sections[header.split()[0].removeprefix("a/")] = body
    return sections


def settings(env):
    zone = env.get(PREFIX + "TIME_ZONE") or "UTC"
    if not re.fullmatch(r"[A-Za-z0-9_+-]+(/[A-Za-z0-9_+-]+)*", zone):
        raise ConfigError(f"{PREFIX}TIME_ZONE is not an IANA time zone name")
    revision = env.get(PREFIX + "ADDON_REVISION") or "1"
    if not re.fullmatch(r"[1-9][0-9]{0,5}", revision):
        raise ConfigError(f"{PREFIX}ADDON_REVISION must be a whole number from 1 to 999999")
    return {
        "component": Path(env.get(PREFIX + "DIR") or "/opt/malrunar/thunderbird-mcp"),
        "app": Path(env.get("MALRUNAR_THUNDERBIRD_APP") or "/opt/malrunar/thunderbird/app"),
        "policy": Path(env[PREFIX + "POLICY_FILE"]) if env.get(PREFIX + "POLICY_FILE") else None,
        "zone": zone,
        "revision": int(revision),
    }


def patched_version(version, revision):
    parts = version.split(".")
    current = int(parts[3]) if len(parts) > 3 else 0
    return ".".join(parts[:3] + [str(max(VERSION_FLOOR, current) + revision)])


def patch_sources(api, bridge, zone):
    for name in PATCHES:
        sections = patch_sections((HERE / "patches" / name).read_text(encoding="utf-8"))
        api = apply_patch(api, sections["extension/mcp_server/api.js"])
        if "mcp-bridge.cjs" in sections:
            bridge = apply_patch(bridge, sections["mcp-bridge.cjs"])
    api = mail_fields.apply(api, (HERE / "mail-fields.js").read_text(encoding="utf-8"), zone)
    # Fail closed: the console token must not have weakened the review window for anyone else.
    if api.count("skipReview && !consoleSend && isSkipReviewBlocked()") != 3:
        raise ValueError("review separation incomplete")
    for marker in ("const isConsoleRequest = consoleSendToken", "CONSOLE_SEND_TOOLS.has(params?.name)",
                   "function sensitiveRuntimeRoots()", "only attach inline files"):
        if marker not in api:
            raise ValueError(f"security marker missing: {marker}")
    if "fs.promises.realpath(filePath)" not in bridge:
        raise ValueError("the bridge has no parent-symlink protection")
    return api, bridge


def merge(base, extra):
    if isinstance(base, dict) and isinstance(extra, dict):
        out = dict(base)
        for key, value in extra.items():
            out[key] = merge(base[key], value) if key in base else value
        return out
    return extra


def policy_text(source, existing, xpi):
    try:
        policy = json.loads(source.read_text(encoding="utf-8"))
        if not isinstance(policy.get("policies"), dict):
            raise ValueError
    except (OSError, ValueError, AttributeError):
        raise ConfigError(f"{PREFIX}POLICY_FILE is not a readable Thunderbird policy file") from None
    if existing.is_file():
        policy = merge(json.loads(existing.read_text(encoding="utf-8")), policy)
    entry = policy["policies"].setdefault("ExtensionSettings", {}).setdefault(
        ADDON_ID, {"installation_mode": "normal_installed", "updates_disabled": True})
    entry["install_url"] = f"file://{xpi}"
    return json.dumps(policy, indent=2) + "\n"


def apply(config):
    component = config["component"]
    xpi, bridge_path = component / "thunderbird-mcp.xpi", component / "mcp-bridge.cjs"
    if not xpi.is_file() or not bridge_path.is_file():
        raise ConfigError(f"no thunderbird-mcp component at {component} ({PREFIX}DIR)")
    with zipfile.ZipFile(xpi) as archive:
        entries = [(info, archive.read(info.filename)) for info in archive.infolist()]
    files = {info.filename: data for info, data in entries}
    api, bridge = patch_sources(files["mcp_server/api.js"].decode(), bridge_path.read_text(encoding="utf-8"), config["zone"])
    manifest = json.loads(files["manifest.json"])
    manifest["version"] = patched_version(manifest["version"], config["revision"])
    target = policy = None
    if config["policy"]:
        if not config["app"].is_dir():
            raise ConfigError(f"no Thunderbird at {config['app']} (MALRUNAR_THUNDERBIRD_APP)")
        target = config["app"] / "distribution" / "policies.json"
        policy = policy_text(config["policy"], target, xpi.resolve())
    changes = {"mcp_server/api.js": api.encode(), "manifest.json": (json.dumps(manifest, indent=2) + "\n").encode()}
    temporary = xpi.with_suffix(".tmp")
    with zipfile.ZipFile(temporary, "w") as archive:
        for info, data in entries:
            archive.writestr(info, changes.get(info.filename, data))
    temporary.replace(xpi)
    bridge_path.write_text(bridge, encoding="utf-8")
    if target:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(policy, encoding="utf-8")
    with (component / "MODIFIED.txt").open("a", encoding="utf-8") as marker:
        marker.write(f"consumer/apply.py: add-on {manifest['version']} and mcp-bridge.cjs patched\n")
    return manifest["version"]


def main():
    try:
        version = apply(settings(os.environ))
    except ConfigError as error:
        print(f"thunderbird-mcp apply: {error}", file=sys.stderr)
        return EX_CONFIG
    except ValueError as error:
        print(f"thunderbird-mcp apply: {error}", file=sys.stderr)
        return 1
    print(f"thunderbird-mcp apply: add-on {version}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
