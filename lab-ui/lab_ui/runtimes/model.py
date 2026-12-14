"""A runtime target and the operations a built-in provider implements."""

import json
import os
import re
import subprocess
from dataclasses import dataclass
from typing import Protocol

OWNER = "lab.gravitee.io.runtime"


@dataclass(frozen=True)
class Target:
    """The connection to one provider. Deployment plans keep this copy, not a pointer to a mutable profile."""

    provider: str
    context: str
    kubeconfig: str = ""
    namespace: str = ""
    remote: bool = False


@dataclass
class Plan:
    """Resolved input and the identity of the target against which it was reviewed."""

    id: str
    target: Target
    identity: dict
    directory: str
    payload: object
    playground: str = ""
    target_id: str = ""


class Provider(Protocol):
    label: str
    capabilities: tuple

    def probe(self, target): ...
    def check_connection(self, target): ...
    def plan(self, target, deployment, directory): ...
    def preview(self, plan): ...
    def start(self, plan): ...
    def inspect(self, plan): ...
    def logs(self, plan, service): ...
    def stop(self, plan): ...
    def remove(self, plan, expected): ...

    def forward(self, plan, service, port, local):
        raise ValueError("This provider doesn't support port forwarding")


def name(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", value):
        raise ValueError("Use a lowercase name with letters, digits and dashes")
    return value


def command(args, *, data=None, timeout=30, stream=False, logs=False):
    """Return stdout, or emit just the action and status on failure. Some clients put credentials in stderr."""
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("COMPOSE_") and k not in ("DOCKER_HOST", "DOCKER_CONTEXT", "KUBECONFIG")}
    try:
        result = subprocess.run(args, input=data, text=True, encoding="utf-8", env=env, timeout=timeout,
                                stdout=None if stream else subprocess.PIPE, stderr=subprocess.STDOUT if logs else subprocess.PIPE, check=False)
    except FileNotFoundError as error:
        raise ValueError(f"{args[0]} is not installed") from error
    except subprocess.TimeoutExpired as error:
        raise RuntimeError(f"{args[0]} did not answer within {timeout} seconds") from error
    if result.returncode:
        raise RuntimeError(f"{args[0]} command failed (exit {result.returncode})")
    return result.stdout or ""


def output(args, **kwargs):
    text = command(args, **kwargs)
    return json.loads(text) if text.strip() else None
