"""The opt-in runtime command, with private deployment records and explicit removal previews."""

import argparse
from dataclasses import asdict
import fcntl
import hashlib
import json
from pathlib import Path
import re
import sys
import uuid

from ..paths import ROOT, write_atomic
from .docker import Docker
from .kubernetes import Kubernetes
from .model import Plan, Target

PROVIDERS = {"docker": Docker(), "kubernetes": Kubernetes()}


def _args(argv):
    parser = argparse.ArgumentParser(prog="gravitee-lab runtime", description="Run an explicit bundle on a managed runtime target")
    parser.add_argument("--state-dir", type=Path, default=ROOT / ".lab" / "deployments")
    actions = parser.add_subparsers(dest="action", required=True)
    for action in ("probe", "plan"):
        p = actions.add_parser(action)
        p.add_argument("--provider", choices=PROVIDERS, required=True)
        p.add_argument("--context", required=True)
        p.add_argument("--kubeconfig", type=Path)
        p.add_argument("--namespace", default="")
        if action == "plan":
            p.add_argument("bundle", type=Path)
    for action in ("start", "inspect", "stop", "logs", "remove", "forward"):
        p = actions.add_parser(action)
        p.add_argument("deployment")
        if action in ("logs", "forward"):
            p.add_argument("service")
        if action == "forward":
            p.add_argument("port", type=int)
            p.add_argument("--local", required=True, type=int)
        if action == "remove":
            p.add_argument("--confirm", help="fingerprint from the removal preview")
    return parser.parse_args(argv)


def _fingerprint(resources):
    return hashlib.sha256(json.dumps(resources, sort_keys=True).encode()).hexdigest()


def _deploy(args):
    action = args.action
    if action in ("probe", "plan"):
        target = Target(args.provider, args.context, str(args.kubeconfig.resolve()) if args.kubeconfig else "", args.namespace)
        provider = PROVIDERS[target.provider]
        if action == "probe":
            provider.probe(target)
            return {"provider": target.provider, "context": target.context, "namespace": target.namespace, "ready": True,
                    "capabilities": provider.capabilities}
        deployment = "gravitee-rt-" + uuid.uuid4().hex[:16]
        plan = provider.plan(target, deployment, args.bundle.resolve(strict=True))
        write_atomic(args.state_dir / (deployment + ".json"), json.dumps(asdict(plan), ensure_ascii=False), mode=0o600)
        return {"deployment": deployment, "provider": target.provider, "context": target.context, **provider.preview(plan)}
    key = args.deployment
    if not re.fullmatch(r"gravitee-rt-[0-9a-f]{16}", key):
        raise ValueError("Choose a runtime deployment ID")
    record = args.state_dir / (key + ".json")
    if not record.is_file() or record.is_symlink():
        raise ValueError("There is no saved plan for this deployment")
    data = json.loads(record.read_text(encoding="utf-8"))
    data["target"] = Target(**data["target"])
    plan = Plan(**data)
    if plan.id != key:
        raise ValueError("The deployment does not match its record")
    provider = PROVIDERS[plan.target.provider]
    if action == "remove":
        resources = provider.inspect(plan)["removes"]
        fingerprint = _fingerprint([key, plan.identity, resources])
        if args.confirm is None:
            return {"deployment": key, "removes": resources, "confirm": fingerprint}
        if args.confirm != fingerprint:
            raise ValueError("Removal confirmation does not match the current deployment")
        provider.remove(plan, resources)
        record.unlink()
        return {"deployment": key, "removed": True}
    if action == "inspect":
        return {"deployment": key, **provider.inspect(plan)}
    if action == "logs":
        return provider.logs(plan, args.service)
    if action == "forward":
        if "port-forward" not in provider.capabilities:
            raise ValueError("Docker publishes its loopback ports directly")
        provider.forward(plan, args.service, args.port, args.local)
        return None
    if action == "start":
        provider.start(plan)
    else:
        provider.stop(plan)
    return {"deployment": key, "action": action}


def main(argv=None):
    args = _args(argv)
    try:
        # Serialize mutations, not reads or long-lived port forwards.
        if args.action in ("plan", "start", "stop", "remove"):
            if args.state_dir.is_symlink():
                raise ValueError("The runtime record folder cannot be a link")
            args.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            with (args.state_dir / ".lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                result = _deploy(args)
        else:
            result = _deploy(args)
    except KeyboardInterrupt:
        return 130
    except (OSError, KeyError, RuntimeError, ValueError) as error:
        print(f"Runtime: {error}", file=sys.stderr)
        return 1
    if result is not None:
        print(result if isinstance(result, str) else json.dumps(result, indent=2))
    return 0
