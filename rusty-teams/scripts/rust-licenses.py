#!/usr/bin/env python3
"""List the Rust packages that end up in the component and keep their licence files.

    cargo metadata --format-version 1 --locked --offline | rust-licenses.py <root package>... <out dir>

Walks the dependency graph of the named workspace packages (every platform's dependencies of them, a superset of
what one target links), writes <out dir>/THIRD-PARTY.txt (name, version, SPDX licence expression, source) and copies
the LICENSE, COPYING and NOTICE files of every package that is not a member of the workspace into
<out dir>/licenses/crates/<name>-<version>/. A package without any such file is listed in the table with its SPDX
expression only: the build fails when that expression is missing too.
"""
import json
import os
import re
import shutil
import sys

LICENSE_FILE = re.compile(r"^(licen[cs]e|copying|notice|unlicense)([-_.].*)?$", re.IGNORECASE)


def main(argv):
    if len(argv) < 3:
        print(__doc__, file=sys.stderr)
        return 2
    roots, out = argv[1:-1], argv[-1]
    data = json.load(sys.stdin)
    packages = {p["id"]: p for p in data["packages"]}
    nodes = {n["id"]: n for n in data["resolve"]["nodes"]}
    wanted = []
    for name in roots:
        ids = [p["id"] for p in data["packages"] if p["name"] == name and p["id"] in data["workspace_members"]]
        if len(ids) != 1:
            print(f"rust-licenses: workspace package {name!r} not found", file=sys.stderr)
            return 1
        wanted.append(ids[0])
    seen, stack = set(), list(wanted)
    while stack:
        current = stack.pop()
        if current in seen:
            continue
        seen.add(current)
        stack.extend(dep["pkg"] for dep in nodes[current]["deps"])
    members = set(data["workspace_members"])
    rows, missing = [], []
    for package_id in sorted(seen - members, key=lambda i: (packages[i]["name"], packages[i]["version"])):
        package = packages[package_id]
        license_expression = package.get("license") or ""
        directory = os.path.dirname(package["manifest_path"])
        files = sorted(f for f in os.listdir(directory) if LICENSE_FILE.match(f) and os.path.isfile(os.path.join(directory, f)))
        if not license_expression and package.get("license_file"):
            license_expression = f"see {os.path.basename(package['license_file'])}"
            files = sorted(set(files) | {os.path.basename(package["license_file"])})
        if not license_expression:
            missing.append(f"{package['name']} {package['version']}")
        target = os.path.join(out, "licenses", "crates", f"{package['name']}-{package['version']}")
        for name in files:
            os.makedirs(target, exist_ok=True)
            shutil.copyfile(os.path.join(directory, name), os.path.join(target, name))
        source = (package.get("source") or "path").replace("registry+https://github.com/rust-lang/crates.io-index", "crates.io")
        rows.append(f"{package['name']} {package['version']}\t{license_expression}\t{source}\t{len(files)} file(s)")
    if missing:
        print("rust-licenses: no licence expression for " + ", ".join(missing), file=sys.stderr)
        return 1
    os.makedirs(out, exist_ok=True)
    with open(os.path.join(out, "THIRD-PARTY.txt"), "w") as handle:
        handle.write("Rust packages built into the web bundle and the backend (from Cargo.lock of the pinned upstream commit + patches).\n")
        handle.write("The list covers the dependencies of the packages " + ", ".join(roots) + " on every platform; the licence files of\n")
        handle.write("each package are in licenses/crates/<name>-<version>/. Columns: package, licence, source, licence files kept.\n\n")
        handle.write("\n".join(rows) + "\n")
    print(f"rust-licenses: {len(rows)} packages", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
