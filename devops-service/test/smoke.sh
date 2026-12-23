#!/usr/bin/env bash
set -euo pipefail
ref="${1:?image reference required}"
timeout 60 docker run --rm --network none --entrypoint /opt/malrunar/devops-service/venv/bin/python "$ref" -c '
from malrunar_devops import Backend
from malrunar_devops.board import AzureBoards
from malrunar_devops.wiki import AzureWiki
from malrunar_devops.linked import read_items
import azure.cli.core, azure.identity, requests
try:
    Backend()
except ValueError:
    pass
else:
    raise AssertionError("missing policy must fail closed")
'
# The opt-in sign-in endpoint and stdio relay inside the image, on loopback only: a round trip through the
# relay client, and the az the image ships asked about a sign-in that does not exist.
timeout 90 docker run --rm --network none -e MALRUNAR_DEVOPS_TOKEN_FILE=/tmp/service-token \
    --entrypoint /opt/malrunar/devops-service/venv/bin/python "$ref" -c '
import json, os, subprocess, sys, urllib.request
from malrunar_devops import az_login, relay
token = "t" * 40
path = os.environ["MALRUNAR_DEVOPS_TOKEN_FILE"]
with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as stream:
    stream.write(token)
assert relay.ensure_started({"echo": relay.Program(lambda: ["cat"])}, default="echo")
client = "/opt/malrunar/devops-service/src/malrunar_devops/relay_client.py"
done = subprocess.run([sys.executable, client], input=b"ping\n", capture_output=True, timeout=20)
assert (done.returncode, done.stdout) == (0, b"ping\n"), done
assert az_login.ensure_started("tenant.example.invalid")

def get(route):
    request = urllib.request.Request("http://127.0.0.1:18393" + route, headers={"Authorization": "Bearer " + token})
    with urllib.request.urlopen(request, timeout=50) as response:
        return json.load(response)

assert get("/az-login") == {"state": "idle", "code": ""}
state = get("/az-token")["state"]
assert state in ("signed_out", "unknown"), state
'
set +e
timeout 60 docker run --rm --network none "$ref"
status=$?
set -e
[ "$status" = 78 ] || { echo "unconfigured service returned $status, expected 78" >&2; exit 1; }
timeout 60 docker run --rm --network none --entrypoint /opt/malrunar/node/bin/node "$ref" --input-type=module -e 'await import("@getpaseo/client/internal/daemon-client"); await import("ws");'
