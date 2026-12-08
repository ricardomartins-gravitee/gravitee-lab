"""The Docker provider uses Compose on a pinned local daemon and a private project."""

import hashlib
import json
from pathlib import Path
from urllib.parse import urlsplit

from ..docker.command import compose_command
from .model import OWNER, Plan, Provider, command, output

PROJECT = "com.docker.compose.project"
KINDS = ("container", "network", "volume")


def _docker(target, *args):
    return ["docker", "--context", target.context, *args]


def _compose(target, directory, deployment, *args):
    return [*compose_command(target.context), "-p", deployment, "--project-directory", directory, *args]


def _digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _escape(value):
    """Resolved Compose strings must not interpolate a second time."""
    if isinstance(value, dict):
        return {key: _escape(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_escape(item) for item in value]
    return value.replace("$", "$$") if isinstance(value, str) else value


def _config(config, deployment, directory):
    files = {}
    if config.get("secrets") or config.get("configs") or config.get("include"):
        raise ValueError("Use Compose services, networks and volumes in a runtime bundle")
    for service in config["services"].values():
        if any(service.get(key) for key in ("container_name", "build", "privileged", "devices", "volumes_from",
                                             "network_mode", "pid", "ipc", "cap_add", "cgroup_parent", "security_opt", "external_links",
                                             "device_cgroup_rules", "credential_spec", "runtime")):
            raise ValueError("The Compose service requests resources outside this runtime's scope")
        if not service.get("image"):
            raise ValueError("Runtime bundles use a prebuilt image for each service")
        for port in service.get("ports") or []:
            if not isinstance(port, dict) or port.get("host_ip") not in ("127.0.0.1", "::1"):
                raise ValueError("Runtime ports must bind to loopback")
        for volume in service.get("volumes") or []:
            if volume.get("type") == "volume" and volume.get("source") in (config.get("volumes") or {}):
                continue
            path = Path(volume.get("source", "/")).resolve()
            if volume.get("type") == "bind" and volume.get("read_only") and path.is_relative_to(directory) and path.is_file():
                files[str(path)] = _digest(path)
            else:
                raise ValueError("Use private named volumes or read-only files inside the bundle")
        service.setdefault("labels", {})[OWNER] = deployment
    for group, drivers in (("networks", (None, "bridge")), ("volumes", (None, "local"))):
        for key, spec in (config.get(group) or {}).items():
            if (spec.get("external") or spec.get("name") not in (None, f"{deployment}_{key}")
                    or spec.get("driver") not in drivers or spec.get("driver_opts")):
                raise ValueError("Use project-owned bridge networks and local volumes")
            spec["name"] = f"{deployment}_{key}"
            spec.setdefault("labels", {})[OWNER] = deployment
    return files


class Docker(Provider):
    label = "Docker"
    capabilities = ("published-ports",)

    def probe(self, target):
        if not target.context or target.kubeconfig or target.namespace:
            raise ValueError("Choose a Docker context")
        context = output(["docker", "context", "inspect", "--", target.context])
        host = context[0]["Endpoints"]["docker"]["Host"]
        if urlsplit(host).scheme not in ("unix", "npipe"):
            raise ValueError("This milestone supports local Docker contexts only")
        identity = {"endpoint": host, "engine": command(_docker(target, "info", "--format", "{{.ID}}")).strip()}
        if not identity["engine"]:
            raise ValueError("Docker did not identify its engine")
        command(_compose(target, ".", "gravitee-probe", "version", "--short"))
        return identity

    def check_connection(self, target):
        try:
            self.probe(target)
        except RuntimeError as error:
            raise RuntimeError("Couldn't check Docker. Verify the context and that Docker and Compose are running") from error

    def plan(self, target, deployment, directory):
        identity = self.probe(target)
        source = directory / "compose.yml"
        if not source.is_file() or source.is_symlink():
            raise ValueError("This bundle has no compose.yml")
        config = output(_compose(target, str(directory), deployment, "-f", str(source), "config", "--format", "json"))
        if not config.get("services"):
            raise ValueError("The bundle has no services")
        files = _config(config, deployment, directory)
        return Plan(deployment, target, identity, str(directory), {"compose": config, "files": files})

    def preview(self, plan):
        spec = plan.payload["compose"]
        return {"services": sorted(spec["services"]), "networks": sorted(spec.get("networks") or {}),
                "volumes": sorted(spec.get("volumes") or {})}

    def _owned(self, plan):
        if self.probe(plan.target) != plan.identity:
            raise ValueError("The Docker engine changed since planning")
        found = {}
        for kind in KINDS:
            flags = {"container": ["-a", "--no-trunc"], "network": ["--no-trunc"], "volume": []}[kind]
            ids = command(_docker(plan.target, kind, "ls", *flags, "-q", "--filter", f"label={PROJECT}={plan.id}")).split()
            found[kind] = output(_docker(plan.target, kind, "inspect", *ids)) if ids else []
            for item in found[kind]:
                labels = (item["Config"] if kind == "container" else item).get("Labels") or {}
                key = labels.get(f"com.docker.compose.{kind if kind != 'container' else 'service'}")
                group = {"container": "services", "network": "networks", "volume": "volumes"}[kind]
                if labels.get(OWNER) != plan.id or labels.get(PROJECT) != plan.id or key not in plan.payload["compose"].get(group, {}):
                    raise ValueError("Docker found a resource that does not belong to this deployment")
        return found

    def _run(self, plan, *args, timeout=40):
        return command(_compose(plan.target, plan.directory, plan.id, "-f", "-", *args),
                       data=json.dumps(_escape(plan.payload["compose"]), ensure_ascii=False), timeout=timeout)

    def start(self, plan):
        self._owned(plan)
        if any(_digest(Path(path)) != digest for path, digest in plan.payload["files"].items()):
            raise ValueError("A mounted file changed. Plan the deployment again.")
        self._run(plan, "up", "-d", timeout=480)

    def inspect(self, plan):
        found = self._owned(plan)
        services = []
        for item in found["container"]:
            ports = []
            for target, hosts in (item["NetworkSettings"]["Ports"] or {}).items():
                ports.extend({"target": target, "host": host["HostIp"], "port": int(host["HostPort"])} for host in hosts or [])
            state = item["State"]
            services.append({"name": item["Config"]["Labels"]["com.docker.compose.service"], "state": state["Status"],
                             "health": (state.get("Health") or {}).get("Status"), "ports": ports})
        return {"services": services, "removes": {kind: sorted(item.get("Id") or item["Name"] for item in rows)
                                                 for kind, rows in found.items()}}

    def logs(self, plan, service):
        found = self._owned(plan)
        ids = [i["Id"] for i in found["container"] if i["Config"]["Labels"]["com.docker.compose.service"] == service]
        if len(ids) != 1:
            raise ValueError("Choose one running or stopped service")
        return command(_docker(plan.target, "logs", "--tail", "100", ids[0]), logs=True)

    def stop(self, plan):
        found = self._owned(plan)
        ids = [i["Id"] for i in found["container"] if i["State"]["Running"]]
        if ids:
            command(_docker(plan.target, "container", "stop", *ids), timeout=120)

    def remove(self, plan, expected):
        found = self._owned(plan)
        ids = {kind: sorted(i.get("Id") or i["Name"] for i in rows) for kind, rows in found.items()}
        if ids != expected:
            raise ValueError("Runtime resources changed. Review removal again.")
        if any(i["State"]["Running"] for i in found["container"]):
            raise ValueError("Stop the deployment before removing it")
        for kind in KINDS:
            if ids[kind]:
                command(_docker(plan.target, kind, "rm", *ids[kind]), timeout=120)
