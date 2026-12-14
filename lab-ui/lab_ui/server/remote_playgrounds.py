"""Run a compatible catalog playground on its own remote Docker project."""

import uuid

from .. import paths
from ..catalogs import service
from ..docker import compose
from ..library import layers, project
from ..runtimes import deployments, ssh_docker, targets
from ..runtimes.providers import PROVIDERS

DOCKER = PROVIDERS["docker"]


def _unsupported(unit, inputs):
    file = unit["file"]
    reach = inputs.get("reach", {}).get(file) or {}
    if (unit.get("seed") or unit.get("addons") or unit.get("setups") or unit.get("restarts")
            or reach.get("missing") or set(reach.get("files") or ()) != {file}
            or any(unit.get("requires", {}).get(key) for key in ("plugins", "license", "images"))
            or not unit["services"]):
        return "Remote Docker needs a self-contained Compose playground with its own services"
    if unit.get("blocked") or unit.get("needs_catalogs"):
        return "Resolve the playground's catalog requirements first"
    return ""


def _source(pid, deployment):
    found, inputs = project.loaded()
    unit = layers.lookup(found, "playground", pid)
    if why := _unsupported(unit, inputs):
        raise ValueError(why)
    service.preflight(found, [("playground", pid)])
    source = paths.ROOT / unit["file"]
    try:
        config = compose._config(["-p", deployment, "--project-directory", str(source.parent), "--env-file", "/dev/null", "-f", str(source)],
                                 "--no-env-resolution", timeout=30, environ=compose.scrubbed_environment())
    except compose.ComposeError as error:
        raise ValueError("Compose could not read this playground with its default settings") from error
    if set(config.get("services") or {}) != set(unit["services"]):
        raise ValueError("Remote Docker needs a self-contained Compose playground with its own services")
    return source.parent.resolve(), config


def _plans(pid):
    for file in sorted(deployments.STATE.glob("gravitee-rt-*.json")):
        if deployments.ID.fullmatch(file.stem) and not file.is_symlink():
            plan = deployments.read(deployments.STATE, file.stem)
            if plan.playground == pid and plan.target.remote and plan.target.provider == "docker":
                yield plan


def listing(pid):
    found, inputs = project.loaded()
    unit = layers.lookup(found, "playground", pid)
    return {"unavailable": _unsupported(unit, inputs), "targets": [row for row in targets.listing()["targets"] if row.get("remote")],
            "deployments": [{"id": plan.id, "target": plan.target_id, "context": plan.target.context} for plan in _plans(pid)]}


def start(pid, target_id):
    target = targets.get(target_id)
    if target.provider != "docker" or not target.remote:
        raise ValueError("Choose a saved remote Docker target")
    with deployments.lock(deployments.STATE):
        plan = next((plan for plan in _plans(pid) if plan.target_id == target_id), None)
        if plan is None:
            key = "gravitee-rt-" + uuid.uuid4().hex[:16]
            folder, config = _source(pid, key)
            plan = DOCKER.plan_playground(target, key, folder, config)
            plan.playground, plan.target_id = pid, target_id
            # A failed or interrupted start can still have resources to inspect or remove.
            deployments.save(deployments.STATE, plan)
        DOCKER.start(plan)
        return {"id": plan.id}


def _plan(pid, key):
    plan = deployments.read(deployments.STATE, key)
    if plan.playground != pid or plan.target.provider != "docker" or not plan.target.remote:
        raise paths.NotFound("No remote deployment for this playground")
    return plan


def inspect(pid, key):
    plan = _plan(pid, key)
    return {"services": DOCKER.inspect(plan)["services"]}


def stop(pid, key):
    with deployments.lock(deployments.STATE):
        DOCKER.stop(_plan(pid, key))
    return {"id": key}


def remove(pid, key, confirm):
    with deployments.lock(deployments.STATE):
        plan = _plan(pid, key)
        resources = DOCKER.inspect(plan)["removes"]
        fingerprint = deployments.fingerprint(plan, resources)
        if confirm is None:
            return {"removes": resources, "confirm": fingerprint}
        if confirm != fingerprint:
            raise ValueError("Runtime resources changed. Review removal again.")
        DOCKER.remove(plan, resources)
        deployments.record(deployments.STATE, key).unlink()
    return {"id": key}


def open_port(pid, key, service_name, port):
    if not isinstance(service_name, str) or type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("Choose a published port on this deployment")
    with deployments.lock(deployments.STATE):
        plan = _plan(pid, key)
        services = DOCKER.inspect(plan)["services"]
        if not any(row["state"] == "running" and row["name"] == service_name
                   and any(p["host"] == "127.0.0.1" and p["port"] == port and p["target"].endswith("/tcp")
                           for p in row["ports"]) for row in services):
            raise ValueError("This port is not published by a running service on the deployment")
        local = ssh_docker.tunnel(plan.identity["endpoint"], key, port)
    return {"url": f"http://127.0.0.1:{local}/"}
