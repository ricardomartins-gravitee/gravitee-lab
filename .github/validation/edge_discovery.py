"""Probe the licensed Edge API in disposable GitHub runners using synthetic test values."""
import base64
import json
import os
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ROOT = "http://127.0.0.1:8083/gamma/organizations/DEFAULT"
CONFIG = "/environments/DEFAULT/modules/edge/configuration"

def api(path, method="GET", body=None):
    auth = base64.b64encode(b"admin:admin").decode()
    request = Request(ROOT + path, method=method, data=None if body is None else json.dumps(body).encode(),
                      headers={"Authorization": "Basic " + auth, "Content-Type": "application/json"})
    try:
        response = urlopen(request, timeout=25)
    except HTTPError as error:
        response = error
    try:
        with response:
            raw = response.read()
            return response.code, json.loads(raw) if raw else None
    except (UnicodeDecodeError, ValueError):
        return response.code, None

def describe(status, body):
    if isinstance(body, dict):
        return {"status": status, "keys": sorted(body), "errors": {key: body[key] for key in
                ("message", "code", "parameters", "details") if key in body}}
    return {"status": status, "type": type(body).__name__}

def main():
    status, modules = api("/modules")
    print("Modules:", status, [m.get("id") for m in modules if isinstance(m, dict)] if isinstance(modules, list) else [])
    status, live = api(CONFIG)
    print("Initial:", describe(status, live))
    desired = {"gatewayUrl": "http://localhost:8082", "reactorUrl": "http://localhost:8099",
               "shadowAi": {"domains": [{"name": "llm.example.test"}], "reportInterval": "PT120S"}}
    if os.environ["APIM_VERSION"] == "4.13.6":
        choices = [{"dnsDomains": [{"name": "llm.example.test"}],
                    "routes": [{"pathPrefix": "/", "apiPath": "/interception/edge-proof"}]}]
    else:
        route = {"path": "/", "apiPath": "/interception/edge-proof",
                 "apiId": "2861892f-bb0a-47c4-9d6d-ac3780d688fa",
                 "planId": "b234a1c3-abaa-44de-aa2c-cb62208b225a",
                 "subscriptionId": "70ed099b-9f06-45bd-ad1f-e858bfc383cc"}
        app = {"name": "Claude Code", "domains": [{"name": "llm.example.test"}],
               "routes": [route], "format": "ANTHROPIC", "vendor": "ANTHROPIC"}
        choices = [{"apps": [app]}]
    for proxy in choices:
        status, wrote = api(CONFIG, "PUT", {**desired, "proxy": proxy})
        print("PUT:", describe(status, wrote))
        if status in (200, 201, 204):
            status, live = api(CONFIG)
            print("Read after write:", describe(status, live))
            if status == 200:
                print("Synthetic configuration:", json.dumps(live))
                code, written = api(CONFIG, "PUT", {**live, "reactorUrl": "http://localhost:8100"})
                print("Changed reactor URL:", describe(code, written))
                print("Changed reactor URL persisted:", api(CONFIG)[1].get("reactorUrl") == "http://localhost:8100")
    if status not in (200, 201, 204):
        raise SystemExit("Edge did not accept a probe configuration.")

if __name__ == "__main__":
    main()
