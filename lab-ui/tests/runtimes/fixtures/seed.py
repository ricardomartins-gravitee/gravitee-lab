"""Seed a real keyless proxy, then prove a request goes through the gateway to the fixture."""

import base64
import json
import os
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

ADMIN = os.environ["PROOF_MANAGEMENT"] + "/management/v2/organizations/DEFAULT/environments/DEFAULT"
GATEWAY = os.environ["PROOF_GATEWAY"]
BACKEND = os.environ["PROOF_BACKEND"]
AUTH = "Basic " + base64.b64encode(("admin:" + os.environ["PROOF_ADMIN_PASSWORD"]).encode()).decode()
MESSAGE = "runtime provider proof"


def call(url, body=None, authenticated=True, method=None):
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Authorization": AUTH, "Content-Type": "application/json"} if authenticated else {}
    with urlopen(Request(url, data, headers=headers, method=method), timeout=5) as response:
        return response.read()


def wait(url, authenticated=True):
    for _ in range(125):
        try:
            return call(url, authenticated=authenticated)
        except (HTTPError, URLError, TimeoutError):
            time.sleep(2)
    raise RuntimeError(f"{url} did not become ready")


def main():
    listed = json.loads(wait(ADMIN + "/apis"))["data"]
    exists = next((api for api in listed if api["name"] == "Runtime provider proof"), None)
    if not exists:
        definition = {
            "api": {"id": "00000000-0000-4000-8000-face10000001", "name": "Runtime provider proof",
                    "description": "Runtime provider test fixture", "apiVersion": "1.0", "definitionVersion": "V4", "type": "PROXY",
                    "listeners": [{"type": "HTTP", "paths": [{"path": "/runtime-proof/"}],
                                   "entrypoints": [{"type": "http-proxy"}]}],
                    "endpointGroups": [{"name": "default-group", "type": "http-proxy",
                                        "endpoints": [{"name": "backend", "type": "http-proxy",
                                                       "configuration": {"target": BACKEND}}]}]},
            "plans": [{"id": "00000000-0000-4000-8000-face100a0001", "name": "Open", "description": "Open proof plan",
                       "definitionVersion": "V4", "mode": "STANDARD", "type": "API",
                       "validation": "AUTO", "security": {"type": "KEY_LESS"}, "status": "PUBLISHED"}],
        }
        exists = json.loads(call(ADMIN + "/apis/_import/definition", definition))
    api = ADMIN + "/apis/" + exists["id"]
    current = json.loads(call(api))
    if current.get("lifecycleState") != "PUBLISHED":
        call(api, {**current, "lifecycleState": "PUBLISHED"}, method="PUT")
    call(api + "/deployments", {"deploymentLabel": "Runtime provider proof"})
    if current.get("state") != "STARTED":
        call(api + "/_start", {})
    result = wait(GATEWAY + "/runtime-proof/", authenticated=False).decode().strip()
    if result != MESSAGE:
        raise RuntimeError("The gateway did not return the private backend's message")
    print(MESSAGE + ": seed and gateway ready", flush=True)


if __name__ == "__main__":
    try:
        main()
    except HTTPError as error:
        raise SystemExit(f"HTTP {error.code}: {error.read().decode(errors='replace')[:700]}") from None
