"""The opt-in runtime command, with private deployment records and explicit removal previews."""

import argparse
import json
from pathlib import Path
import sys
import uuid

from . import deployments
from .model import Target
from .providers import PROVIDERS


def _args(argv):
    parser = argparse.ArgumentParser(prog="gravitee-lab runtime", description="Run an explicit bundle on a managed runtime target")
    parser.add_argument("--state-dir", type=Path, default=deployments.STATE)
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
        deployments.save(args.state_dir, plan)
        return {"deployment": deployment, "provider": target.provider, "context": target.context, **provider.preview(plan)}
    key = args.deployment
    plan = deployments.read(args.state_dir, key)
    record = deployments.record(args.state_dir, key)
    provider = PROVIDERS[plan.target.provider]
    if action == "remove":
        resources = provider.inspect(plan)["removes"]
        fingerprint = deployments.fingerprint(plan, resources)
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
            with deployments.lock(args.state_dir):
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
