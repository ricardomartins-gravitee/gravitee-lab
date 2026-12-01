"""Verify the Edge seed lifecycle on isolated APIM stacks with a disposable playground."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import uuid

import requests

MAPI = "http://127.0.0.1:8083"
SCOPE = "/organizations/DEFAULT/environments/DEFAULT"
EDGE = MAPI + "/gamma" + SCOPE + "/modules/edge/configuration"
APIS = MAPI + "/management/v2" + SCOPE + "/apis"
API_NAME = "Edge seed proof"
APP = "Edge proof caller"
PLAN = "Edge proof access"
PATH = "/interception/edge-proof"
FIRST = "http://localhost:8099"
CHANGED = "http://localhost:8100"
session = requests.Session()
session.auth = ("admin", "admin")
SEED = """
import requests
import runpy
request = requests.Session.request
def traced(self, method, url, *args, **kwargs):
    if method.upper() == "PUT" and str(url).endswith("/modules/edge/configuration"):
        print("Edge configuration PUT", flush=True)
    return request(self, method, url, *args, **kwargs)
requests.Session.request = traced
runpy.run_path("seeder/seed.py", run_name="__main__")
"""


def write(root, path, value):
    file = root / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(json.dumps(value) + "\n")


def records(root):
    file = root / "state" / "created.json"
    return json.loads(file.read_text()) if file.exists() else []


def seed(root, label, writes=0, remove=False):
    print(label, flush=True)
    env = {**os.environ, "SEED_DIR": str(root / "seed"), "STATE_DIR": str(root / "state"),
           "APIM_MANAGEMENT_URL": MAPI, "APIM_USERNAME": "admin", "APIM_PASSWORD": "admin", "SEED_WORKERS": "1"}
    args = [sys.executable, "-c", SEED] + (["--remove"] if remove else [])
    run = subprocess.run(args, env=env, capture_output=True, text=True, timeout=250)
    output = run.stdout.splitlines()
    for line in output:
        if line.startswith(("[edge]", "[seed]", "[versions]")):
            print(line, flush=True)
    assert run.returncode == 0, f"Seeder exited with {run.returncode}"
    count = output.count("Edge configuration PUT")
    print(f"Edge PUT requests: {count}", flush=True)
    assert count == writes, f"Expected {writes} Edge configuration PUTs"
    return "\n".join(output)


def live():
    response = session.get(EDGE, timeout=20)
    if response.status_code == 404:
        return None
    response.raise_for_status()
    return response.json()


def apis(root):
    api = {"id": str(uuid.uuid4()), "name": API_NAME, "apiVersion": "1.0", "definitionVersion": "V4",
           "description": "Disposable Edge playground API", "type": "PROXY", "flows": [],
           "listeners": [{"type": "HTTP", "paths": [{"path": PATH}],
                          "entrypoints": [{"type": "http-proxy", "configuration": {}}]}],
           "endpointGroups": [{"name": "default", "type": "http-proxy", "loadBalancer": {"type": "ROUND_ROBIN"},
                               "endpoints": [{"name": "fixture", "type": "http-proxy", "weight": 1,
                                              "configuration": {"target": "http://edge-proof-backend:80"}}]}]}
    legacy = os.environ["APIM_VERSION"] == "4.13.6"
    plan = {"id": str(uuid.uuid4()), "name": PLAN, "description": "Edge proof subscription", "definitionVersion": "V4",
            "validation": "AUTO", "mode": "STANDARD", "status": "PUBLISHED", "flows": [], "security": {"type": "API_KEY" if legacy else "KEY_LESS"}}
    write(root, "seed/apim/apis/edge-proof.json", {"api": api, "plans": [plan]})
    if legacy:
        write(root, "seed/apim/applications/caller.yaml", {"name": APP, "description": "Disposable Edge proof caller"})
        write(root, "seed/apim/subscriptions/proof.yaml", {"subscriptions": [{"api": API_NAME, "plan": PLAN, "application": APP}]})
    seed(root, "Provision the fixture API and plan")
    ids = {row["kind"]: row["id"] for row in records(root)}
    result = session.get(f"{APIS}/{ids['api']}/plans", timeout=20)
    result.raise_for_status()
    plan_id = next(p["id"] for p in result.json()["data"] if p["name"] == PLAN)
    return {"apiId": ids["api"], "planId": plan_id}


def desired(ids):
    domains = [{"name": "api.anthropic.com"}]
    if os.environ["APIM_VERSION"] == "4.13.6":
        proxy = {"dnsDomains": domains, "routes": [{"pathPrefix": "/v1/messages", "apiPath": PATH, "provider": "anthropic"}]}
    else:
        proxy = {"apps": [{"name": "Claude Code", "format": "ANTHROPIC", "vendor": "ANTHROPIC", "domains": domains,
                           "routes": [{"path": "/v1/messages", "apiPath": PATH, **ids}]}]}
    return {"gatewayUrl": "http://localhost:8082", "reactorUrl": FIRST, "proxy": proxy,
            "shadowAi": {"domains": domains, "reportInterval": "PT120S"}}


def verify(root, ids):
    file = "seed/edge/configuration.yaml"
    fresh = root / "first"
    later = root / "restore"
    given = desired(ids)

    assert live() is None, "The disposable environment already has an Edge configuration"
    write(fresh, file, given)
    seed(fresh, "First Edge seed", writes=1)
    [record] = records(fresh)
    current = live()
    assert record["before"] is None and record["wrote"] == current
    assert current["reactorUrl"] == FIRST and current["shadowAi"]["reportInterval"] == "PT2M"
    from lab_seeder.common import contains
    assert contains(current["proxy"], given["proxy"]), "Edge changed the fixture proxy"
    output = seed(fresh, "Re-seed the same fixture")
    assert "Edge configuration up to date" in output and live() == current and records(fresh) == [record]

    write(fresh, file, {"reactorUrl": CHANGED})
    seed(fresh, "Change reactor URL with a partial file", writes=1)
    baseline = {**current, "reactorUrl": CHANGED}
    assert live() == baseline
    output = seed(fresh, "Remove when the environment had no Edge configuration", remove=True)
    assert "interception still points at the playground's APIs" in output and live() == baseline and not records(fresh)

    write(later, file, {"reactorUrl": FIRST})
    seed(later, "Save over a configuration that already exists", writes=1)
    [record] = records(later)
    assert record["before"] == baseline and live() == current
    output = seed(later, "Remove and restore the original configuration", writes=1, remove=True)
    assert "Previous Edge configuration restored" in output and live() == baseline and not records(later)

    seed(later, "Save over the shared configuration again", writes=1)
    changed_outside = {**live(), "reactorUrl": "http://localhost:8101"}
    session.put(EDGE, json=changed_outside, timeout=20).raise_for_status()
    output = seed(later, "Remove after an independent edit", remove=True)
    assert "Edge configuration changed since the seed saved it" in output
    assert live() == changed_outside and not records(later)


def main():
    with tempfile.TemporaryDirectory(prefix="edge-proof-") as folder:
        resources = Path(folder) / "resources"
        try:
            ids = apis(resources)
            verify(Path(folder), ids)
        finally:
            if records(resources):
                api = next((r["id"] for r in records(resources) if r["kind"] == "api"), None)
                seed(resources, "Remove the fixture resources", remove=True)
                assert not records(resources)
                if api:
                    assert session.get(f"{APIS}/{api}", timeout=20).status_code == 404


if __name__ == "__main__":
    main()
