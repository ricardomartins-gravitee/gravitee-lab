"""Run the runtime CLI against real Gravitee fixtures and verify scoped cleanup.

Docker uses a fresh Compose project. Kubernetes requires an explicitly named, disposable kind
context and a local copy of the official Helm chart. It creates a new test namespace every time.
"""

import argparse
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
from urllib.error import URLError
from urllib.request import urlopen
import uuid

FIXTURE = Path(__file__).parent / "fixtures"
ROOT = Path(__file__).resolve().parents[3]
MESSAGE = "runtime provider proof"
OWNER = "lab.gravitee.io.runtime"


def run(*args, data=None, timeout=100):
    return subprocess.check_output(args, input=data, text=True, encoding="utf-8", timeout=timeout, cwd=ROOT)


def obj(version, kind, resource, **fields):
    return {"apiVersion": version, "kind": kind, "metadata": {"name": resource}, **fields}


def deployment(resource, container, port):
    selector = {"app": resource}
    workload = obj("apps/v1", "Deployment", resource, spec={
        "replicas": 1, "selector": {"matchLabels": selector},
        "template": {"metadata": {"labels": selector}, "spec": {"containers": [container]}},
    })
    service = obj("v1", "Service", resource, spec={"selector": selector, "ports": [{"port": port}]})
    return workload, service


def build_kubernetes(directory, chart, namespace):
    import yaml  # The test harness uses the seeder test dependencies. The provider reads native JSON only.

    values = FIXTURE / "helm-values.yml"
    rendered = run("helm", "template", "proof", chart, "-n", namespace, "-f", str(values))
    objects = [x for x in yaml.safe_load_all(rendered) if x]
    mongo = {"name": "mongo", "image": "mongo:8.0.34", "volumeMounts": [{"name": "db", "mountPath": "/data/db"}]}
    mongo_objects = deployment("mongo", mongo, 27017)
    mongo_objects[0]["spec"]["template"]["spec"]["volumes"] = [{"name": "db", "persistentVolumeClaim": {"claimName": "mongo"}}]
    objects += mongo_objects
    objects.append(obj("v1", "PersistentVolumeClaim", "mongo", spec={
        "accessModes": ["ReadWriteOnce"], "resources": {"requests": {"storage": "1Gi"}},
    }))
    objects += deployment("backend", {"name": "backend", "image": "busybox:1.37.0",
                                       "command": ["sh", "-c", f"printf '{MESSAGE}' > /tmp/index.html && exec httpd -f -p 8080 -h /tmp"]}, 8080)
    elastic = {"name": "elasticsearch", "image": "docker.elastic.co/elasticsearch/elasticsearch:9.5.5",
               "env": [{"name": k, "value": v} for k, v in (
                   ("discovery.type", "single-node"), ("xpack.security.enabled", "false"),
                   ("node.store.allow_mmap", "false"), ("ES_JAVA_OPTS", "-Xms256m -Xmx256m"))]}
    objects += deployment("elasticsearch", elastic, 9200)
    objects.append(obj("v1", "ConfigMap", "seed", data={"input.py": (FIXTURE / "seed.py").read_text(encoding="utf-8")}))
    env = {"PROOF_MANAGEMENT": "http://proof-apim-api:83", "PROOF_GATEWAY": "http://proof-apim-gateway:82",
           "PROOF_BACKEND": "http://backend:8080", "PROOF_ADMIN_PASSWORD": os.environ.get("PROOF_ADMIN_PASSWORD", "admin")}
    seed = {"name": "seed", "image": "python:3.12-alpine", "command": ["python", "-B", "/seed/input.py"],
            "env": [{"name": k, "value": v} for k, v in env.items()], "volumeMounts": [{"name": "seed", "mountPath": "/seed"}]}
    objects.append(obj("batch/v1", "Job", "seed", spec={"backoffLimit": 0, "template": {"spec": {
        "restartPolicy": "Never", "containers": [seed], "volumes": [{"name": "seed", "configMap": {"name": "seed"}}],
    }}}))
    (directory / "kubernetes.json").write_text(json.dumps(objects), encoding="utf-8")


def wait_until(check, reason, timeout=360):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if check():
                return
        except (URLError, OSError):
            pass
        time.sleep(3)
    raise RuntimeError(reason)


def responds(port):
    with urlopen(f"http://127.0.0.1:{port}/runtime-proof/", timeout=4) as response:
        return response.read().decode().strip() == MESSAGE


def cli(state_dir):
    return [sys.executable, "-B", str(ROOT / "lab-ui/runtime.py"), "--state-dir", str(state_dir)]


def checked(cmd, *args):
    return json.loads(run(*cmd, *args, timeout=500))


def lifecycle(cmd, plan, provider, http_proof, before_remove=lambda: None):
    key = plan["deployment"]

    def status():
        return checked(cmd, "inspect", key)

    stopped = False
    try:
        checked(cmd, "start", key)

        def seeded():
            rows = [s for s in status()["services"] if s["name"] == "seed"]
            if any(r["state"] == "failed" for r in rows):
                raise RuntimeError("Seed Job failed: " + run(*cmd, "logs", key, "seed")[-800:])
            if rows and rows[0]["state"] in ("completed", "exited"):
                logs = run(*cmd, "logs", key, "seed")
                if MESSAGE not in logs:
                    raise RuntimeError("The seed exited before proving a gateway call: " + logs[-800:])
                return True
            return False

        wait_until(seeded, "The proof seed never completed")
        http_proof(cmd, key, status)
        checked(cmd, "stop", key)
        stopped = True
        before_remove()
    finally:
        try:
            if not stopped and status()["services"]:
                checked(cmd, "stop", key)
            preview = checked(cmd, "remove", key)
            checked(cmd, "remove", key, "--confirm", preview["confirm"])
        except Exception:
            print(f"Use runtime inspection to review the incomplete {provider} deployment {key}", file=sys.stderr)
            raise
    print(f"{provider}: seeded API answered through the gateway; managed resources removed", flush=True)


def docker(state, context):
    cmd = cli(state)
    plan = checked(cmd, "plan", "--provider", "docker", "--context", context, str(FIXTURE))

    def http_proof(_cmd, _key, status):
        row = next(s for s in status()["services"] if s["name"] == "gateway")
        port = next(p["port"] for p in row["ports"] if p["target"] == "8082/tcp")
        assert responds(port)

    def kept():
        ids = checked(cmd, "inspect", plan["deployment"])["removes"]
        assert ids["volume"], "Stopping the deployment lost its named volume"

    lifecycle(cmd, plan, "Docker", http_proof, kept)


def kubernetes(area, context, kubeconfig, chart):
    if not context.startswith("kind-"):
        raise ValueError("Use an explicitly named disposable kind cluster")
    namespace = "lab-proof-" + uuid.uuid4().hex[:10]
    kubectl = ["kubectl", "--kubeconfig", kubeconfig, "--context", context, "--namespace", namespace]
    run(*kubectl, "create", "namespace", namespace)
    try:
        neighbor = json.loads(run(*kubectl, "create", "configmap", "neighbor", "--from-literal=sentinel=keep", "-o", "json"))
        bundle = area / "bundle"
        bundle.mkdir()
        build_kubernetes(bundle, chart, namespace)
        cmd = cli(area / "state")
        plan = checked(cmd, "plan", "--provider", "kubernetes", "--context", context, "--namespace", namespace,
                       "--kubeconfig", kubeconfig, str(bundle))

        def http_proof(cmd, key, _status):
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            with subprocess.Popen([*cmd, "forward", key, "proof-apim-gateway", "82", "--local", str(port)],
                                  stdout=subprocess.DEVNULL, start_new_session=True) as forward:
                try:
                    wait_until(lambda: responds(port), "The forwarded gateway never answered", timeout=45)
                finally:
                    # The CLI owns the port forward subprocess in this separate session.
                    os.killpg(forward.pid, 15)

        lifecycle(cmd, plan, "Kubernetes", http_proof)
        still = json.loads(run(*kubectl, "get", "configmap", "neighbor", "-o", "json"))
        assert still["metadata"]["uid"] == neighbor["metadata"]["uid"] and still["data"] == {"sentinel": "keep"}
        wait_until(lambda: not any(json.loads(run(*kubectl, "get", group, "-l", OWNER, "-o", "json"))["items"]
                                   for group in ("deployment,job,service,configmap,pvc",)), "Runtime objects remained")
        print("Kubernetes: the neighboring object was unchanged.", flush=True)
    finally:
        run(*kubectl, "delete", "namespace", namespace, "--wait=false")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--provider", choices=("docker", "kubernetes"), required=True)
    parser.add_argument("--context", required=True)
    parser.add_argument("--kubeconfig")
    parser.add_argument("--chart")
    parser.add_argument("--artifacts", type=Path, help="temporary proof records to retain if a test fails")
    args = parser.parse_args()
    if args.provider == "kubernetes" and (not args.kubeconfig or not args.chart):
        parser.error("Kubernetes needs --kubeconfig and --chart")
    area = args.artifacts or Path(tempfile.mkdtemp(prefix="gravitee-runtime-proof-"))
    area.mkdir(mode=0o700, parents=True, exist_ok=True)
    if args.provider == "docker":
        docker(area, args.context)
    else:
        kubernetes(area, args.context, args.kubeconfig, args.chart)


if __name__ == "__main__":
    main()
