"""A live, disposable proof of tool authorization with a public example.

Run only on an empty GitHub-hosted Docker runner. It uses the checked-out seeder,
a pinned public catalog, and the runner's configured Gravitee license.
"""
import base64
import copy
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

import yaml

LAB = Path.cwd()
BANK = Path(os.environ["PROOF_CATALOG"]) / "playgrounds/acme-bank"
PROJECT = "gravitee-studio-authz-proof"
STUDIO = "Tool authorization proof"
TOOL_FLOW = "Tool authorization"
DENY_MESSAGE = "Denied by custom tool authorization proof"
JWT = ""
AME = "http://127.0.0.1:8092"
GATEWAY = "http://127.0.0.1:8082"
ADMIN_BASE = "http://127.0.0.1:8083/management/v2/organizations/DEFAULT/environments/DEFAULT/apis"
PUBLIC_PASSWORD = "ProofA9!" + secrets.token_urlsafe(18)
TRAFFIC_SECRET = secrets.token_hex(20)
RESOURCE_SECRET = secrets.token_hex(20)
OWNERS = {"BANK_DEMO_PASSWORD": PUBLIC_PASSWORD, "TRAFFIC_CLIENT_SECRET": TRAFFIC_SECRET,
          "MCP_RESOURCE_SECRET": RESOURCE_SECRET, "WEB_CLIENT_SECRET": secrets.token_hex(20),
          "ACE_CLIENT_SECRET": secrets.token_hex(20)}
PORTS = {"apim": "4.13.13", "am": "4.13.9"}


def run(argv, **kw):
    return subprocess.run(argv, check=True, text=True, **kw)


def request(url, payload=None, headers=None, **kw):
    req = urllib.request.Request(url, data=payload, headers=headers or {}, **kw)
    try:
        with urllib.request.urlopen(req, timeout=20) as response:
            return response.status, response.headers, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.headers, error.read()


def admin(url):
    encoded = base64.b64encode(b"admin:admin").decode()
    code, _, raw = request(url, headers={"Authorization": "Basic " + encoded})
    if code != 200:
        raise RuntimeError(f"Management API returned HTTP {code}")
    return json.loads(raw)


def studio(name):
    rows = admin(ADMIN_BASE + "?perPage=100")["data"]
    [item] = [r for r in rows if r["name"] == name]
    return admin(ADMIN_BASE + "/" + item["id"])


def token():
    form = urllib.parse.urlencode({"grant_type": "password", "username": "alice@acme-bank.test",
                                  "password": PUBLIC_PASSWORD}).encode()
    basic = base64.b64encode(f"acme-bank-traffic:{TRAFFIC_SECRET}".encode()).decode()
    code, _, raw = request(AME + "/acme-bank/oauth/token", form,
                           {"Content-Type": "application/x-www-form-urlencoded", "Authorization": "Basic " + basic})
    if code != 200:
        raise RuntimeError(f"The synthetic demo login returned HTTP {code}")
    return json.loads(raw)["access_token"]


def mcp(path, method, params, session=None, protocol=None):
    headers = {"Authorization": "Bearer " + JWT, "Content-Type": "application/json",
               "Accept": "application/json, text/event-stream"}
    if session:
        headers["Mcp-Session-Id"] = session
    if protocol:
        headers["MCP-Protocol-Version"] = protocol
    message = {"jsonrpc": "2.0", "method": method, "params": params}
    if not method.startswith("notifications/"):
        message["id"] = 1
    status, headers, raw = request(GATEWAY + path, json.dumps(message).encode(), headers)
    mime = raw.decode(errors="replace")
    line = next((row[5:].lstrip() for row in mime.splitlines() if row.startswith("data:")), mime)
    try:
        body = json.loads(line)
    except ValueError:
        body = None
    return status, headers, mime, body


def diagnostic(status, raw, body):
    problem = body.get("error") if isinstance(body, dict) else None
    msg = (problem or {}).get("message") if isinstance(problem, dict) else None
    if not msg and isinstance(body, dict):
        msg = body.get("message")
    if not isinstance(msg, str):
        msg = raw
    for value in (JWT, PUBLIC_PASSWORD, TRAFFIC_SECRET, RESOURCE_SECRET):
        if value:
            msg = msg.replace(value, "[redacted]")
    return f"HTTP {status}: {msg[:180]!r}"


def probe(path, expect_marker=None):
    end = time.monotonic() + 85
    details = "no response"
    while time.monotonic() < end:
        status, headers, body, parsed = mcp(path, "initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                                           "clientInfo": {"name": "studio-authorization-proof", "version": "1.0"}})
        session = headers.get("Mcp-Session-Id")
        protocol = (parsed or {}).get("result", {}).get("protocolVersion") if isinstance(parsed, dict) else None
        if status == 200 and protocol:
            notice, _, _, _ = mcp(path, "notifications/initialized", {}, session, protocol)
            if notice not in (200, 202, 204):
                raise RuntimeError(f"Gateway did not accept notifications/initialized (HTTP {notice})")
            status, _, body, parsed = mcp(path, "tools/list", {}, session, protocol)
            tools = (parsed or {}).get("result", {}).get("tools", []) if isinstance(parsed, dict) else []
            if status == 200 and {row["name"] for row in tools} >= {"get_exchange_rate", "find_branches"}:
                break
        details = diagnostic(status, body, parsed)
        time.sleep(3)
    else:
        raise RuntimeError(f"Gateway did not initialize and list both fixture tools ({details})")
    # Deployment in Management completes before the gateway's authorization snapshot is refreshed.
    deadline = time.monotonic() + 100
    while True:
        status, _, body, parsed = mcp(path, "tools/call", {"name": "get_exchange_rate",
                                  "arguments": {"base": "EUR", "quote": "USD", "amount": 1}}, session, protocol)
        if status == 200 and isinstance(parsed, dict) and not parsed.get("error") and not parsed.get("result", {}).get("isError") and parsed.get("result", {}).get("content"):
            break
        if time.monotonic() >= deadline or status not in (403, 404, 503):
            raise RuntimeError("Allowed tool did not return a result: " + diagnostic(status, body, parsed))
        time.sleep(4)
    status, _, body, parsed = mcp(path, "tools/call", {"name": "find_branches", "arguments": {"city": "London"}},
                                 session, protocol)
    if status != 403 or expect_marker and expect_marker not in body:
        raise RuntimeError("Denied tool did not return the custom policy refusal: " + diagnostic(status, body, parsed))
    print(f"Gateway {path}: allowed authenticated tool returns 200; denied tool returns 403", flush=True)


def write(file, value):
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(yaml.safe_dump(value, sort_keys=False), encoding="utf-8")


def configure(directory):
    src = BANK / "seed"
    seed = directory / "seed"
    state = directory / "state"
    shutil.copytree(src / "am", seed / "am")
    state.mkdir()
    for filename in ("authz/entities.yaml", "authz/schemas/acme-bank.yaml", "aim/mcp-servers/acme-bank-mcp.yaml"):
        target = seed / filename
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src / filename, target)
    permit = (src / "authz/policies/04-public-tools-for-everyone-signed-in.yaml").read_text()
    permit = permit.replace(', Action::"<server>.simulate_loan", Action::"<server>.find_branches"', "")
    assert 'get_exchange_rate' in permit and 'find_branches' not in permit
    rules = seed / "authz/policies"
    rules.mkdir()
    (rules / "permit.yaml").write_text(permit, encoding="utf-8")
    spec = yaml.safe_load((src / "aim/studios/acme-bank-toolkit.yaml").read_text())
    spec["tools"] = [t for t in spec["tools"] if t["tool"] in ("get_exchange_rate", "find_branches")]
    assert len(spec["tools"]) == 2 and spec["fga"] is True
    write(seed / "aim/studios/baseline.yaml", spec)
    env = {**OWNERS, "APIM_MANAGEMENT_URL": "http://apim-management-api:8083",
           "APIM_USERNAME": "admin", "APIM_PASSWORD": "admin", "APIM_GATEWAY_URL": GATEWAY,
           "GATEWAY_INTERNAL_URL": "http://apim-gateway:8082",
           "AM_MANAGEMENT_URL": "http://am-management-api:8093", "AM_USERNAME": "admin", "AM_PASSWORD": "adminadmin",
           "AM_GATEWAY_URL": "http://am-gateway:8092", "AM_PUBLIC_URL": AME, "BANK_MCP_URL": "http://bank-mcp:8000",
           "BANK_WEB_URL": "http://localhost:8110", "BANK_WEB_LOOPBACK_URL": "http://127.0.0.1:8110"}
    overlay = {
        "services": {
            "bank-mcp": {"build": {"context": str(BANK / "apps/bank-mcp")},
                         "networks": ["internal"], "environment": {"ADMIN_TOKEN": secrets.token_hex(24),
                         "ALLOWED_HOSTS": "bank-mcp,localhost,127.0.0.1"},
                         "healthcheck": {"test": ["CMD", "python", "-c",
                                            "import urllib.request; urllib.request.urlopen('http://localhost:8000/health')"],
                                         "interval": "5s", "timeout": "3s", "retries": 30}},
            "proof-seed": {"build": {"context": str(LAB / "seeder")}, "networks": ["internal"],
                           "environment": env, "volumes": [f"{seed}:/seed:ro", f"{state}:/state"]},
        }
    }
    config = directory / "compose.json"
    config.write_text(json.dumps(overlay), encoding="utf-8")
    return config, seed, state, spec


def proof():
    global JWT
    assert os.environ.get("GITHUB_ACTIONS") == "true" and os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted"
    assert run(["docker","ps","-aq"], capture_output=True).stdout.strip() == "", "The proof needs an empty Docker engine"
    for label, version in PORTS.items():
        assert re.fullmatch(r"\d+\.\d+\.\d+",version)
        os.environ[label.upper() + "_VERSION"] = version
    with tempfile.TemporaryDirectory(prefix="studio-authz-proof-", dir=os.environ["RUNNER_TEMP"]) as temp:
        config, seed, state, spec = configure(Path(temp))
        compose = ["docker","compose","--progress","plain","-p",PROJECT,"-f","docker-compose.yml","-f",str(config)]
        try:
            run([*compose,"up","-d","--build","--wait","--wait-timeout","420","apim-gateway","am-gateway","bank-mcp"])
            run([*compose,"build","proof-seed"])
            run([*compose,"run","--rm","--no-deps","proof-seed"])
            JWT = token()
            built_in, = [f for f in studio(spec["name"])["flows"] if f["name"]=="FGA Authorization"]
            pep = next(row for row in built_in["request"] if row.get("policy") == "authz-pep")
            original_config = pep.get("configuration") or {}
            if isinstance(original_config, str):
                original_config = json.loads(original_config)
            print("Baseline policy expression fields:", sorted(original_config), flush=True)
            probe(spec["contextPath"])
            custom_flow = {k: copy.deepcopy(v) for k,v in built_in.items()
                           if k in ("name","enabled","selectors","request","response","publish","subscribe","tags")}
            custom_flow["name"] = TOOL_FLOW
            checks = [s for s in custom_flow["request"] if s.get("policy")=="authz-pep"]
            assert len(checks)==1 and checks[0].get("enabled",True)
            check = checks[0]
            cfg = check["configuration"]
            if isinstance(cfg, str):
                cfg = json.loads(cfg)
            cfg.update(denyMessage=DENY_MESSAGE,denyStatus=403)
            check["configuration"] = cfg
            custom = {**spec, "name":STUDIO, "contextPath":"/proof/custom-tool-authorization",
                      "fga":False, "flows":[custom_flow]}
            write(seed/"aim/studios/custom.yaml",custom)
            run([*compose,"run","--rm","--no-deps","proof-seed"])
            api=studio(STUDIO)
            active=[f for f in api["flows"] if f["name"]==TOOL_FLOW]
            assert len(active)==1 and not any(f["name"]=="FGA Authorization" for f in api["flows"])
            original=active[0]["id"]
            assert original
            record, = [r for r in json.loads((state/"created.json").read_text()) if r.get("id")==api["id"] and r.get("kind")=="studio"]
            assert record["authorizationFlowIds"]=={TOOL_FLOW:original}
            probe(custom["contextPath"],DENY_MESSAGE)
            run([*compose,"run","--rm","--no-deps","proof-seed"])
            api=studio(STUDIO)
            active, = [f for f in api["flows"] if f["name"]==TOOL_FLOW]
            record, = [r for r in json.loads((state/"created.json").read_text()) if r.get("id")==api["id"] and r.get("kind")=="studio"]
            assert active["id"] and record["authorizationFlowIds"]=={TOOL_FLOW:active["id"]}
            probe(custom["contextPath"],DENY_MESSAGE)
            print("Live gateway proof passed again after re-seed; the stored flow ID matches the deployed flow.",flush=True)
        except Exception:
            logs = run([*compose, "logs", "--no-color", "--tail", "300", "apim-gateway"], capture_output=True).stdout
            for line in logs.splitlines():
                if any(word in line.lower() for word in ("snapshot", "cedar", "not allowed", "authz", "decision", "pep")):
                    if not any(word in line.lower() for word in ("bearer", "license", "token", "password", "secret")):
                        print(line[:320], flush=True)
            raise
        finally:
            run([*compose,"ps","-a"])
            run([*compose,"down","-v"])


if __name__ == "__main__":
    proof()
