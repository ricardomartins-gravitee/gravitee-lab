"""The Docker provider uses Compose on a pinned daemon and a private project."""

import hashlib
import json
from pathlib import Path
from urllib.parse import urlsplit

from ..docker.command import compose_command, docker_command
from . import ssh_docker
from .model import OWNER, Plan, Provider, command, output

PROJECT = "com.docker.compose.project"
KINDS = ("container", "network", "volume")


def _docker(target, *args, endpoint=None):
    return [*docker_command(target.context, endpoint=endpoint), *args]


def _endpoint(plan):
    return plan.identity["endpoint"] if plan.target.remote else None


def _planned_docker(plan, *args):
    return _docker(plan.target, *args, endpoint=_endpoint(plan))


def _compose(target, directory, deployment, *args, endpoint=None):
    return [*compose_command(target.context, endpoint=endpoint), "-p", deployment, "--project-directory", directory, *args]


def contexts():
    return [json.loads(line) for line in command(["docker", "context", "ls", "--format", "{{json .}}"]).splitlines()]


def remote_contexts():
    names = []
    for row in contexts():
        try:
            ssh_docker.ssh_args(row["DockerEndpoint"])
        except ValueError:
            continue
        names.append(row["Name"])
    return sorted(names)


def _local_engines():
    for row in contexts():
        if urlsplit(row["DockerEndpoint"]).scheme not in ("unix", "npipe"):
            continue
        try:
            yield command(["docker", "--context", row["Name"], "info", "--format", "{{.ID}}"], timeout=4).strip()
        except RuntimeError:
            continue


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
        if target.remote:
            ssh_docker.ssh_args(host)
        elif urlsplit(host).scheme not in ("unix", "npipe"):
            raise ValueError("This milestone supports local Docker contexts only")
        endpoint = host if target.remote else None
        engine = command(_docker(target, "info", "--format", "{{.ID}}", endpoint=endpoint)).strip()
        identity = {"endpoint": host, "engine": engine}
        if not identity["engine"]:
            raise ValueError("Docker did not identify its engine")
        if target.remote and identity["engine"] in _local_engines():
            raise ValueError("This SSH context points to a Docker engine on this machine")
        command(_compose(target, ".", "gravitee-probe", "version", "--short", endpoint=endpoint))
        return identity

    def check_connection(self, target):
        try:
            self.probe(target)
        except RuntimeError as error:
            raise RuntimeError("Couldn't check Docker. Verify the context and that Docker and Compose are running") from error

    def plan_playground(self, target, deployment, folder, config):
        if not target.remote:
            raise ValueError("Choose a remote Docker target")
        identity = self.probe(target)
        for service in config["services"].values():
            if any(service.get(key) for key in ("env_file", "label_file", "develop", "extra_hosts")):
                raise ValueError("Remote Docker requires self-contained services")
            service.pop("container_name", None)
            for port in service.get("ports") or []:
                if port.get("protocol", "tcp") != "tcp" or port.get("host_ip") != "127.0.0.1":
                    raise ValueError("Remote Docker supports TCP ports bound to 127.0.0.1")
                port.pop("published", None)
        files = _config(config, deployment, folder)
        names = {path: f"input-{i}" for i, path in enumerate(sorted(files))}
        remote = ssh_docker.directory(identity["endpoint"], deployment) if files else ""
        for service in config["services"].values():
            for mount in service.get("volumes") or []:
                if mount["type"] == "bind":
                    mount["source"] = f"{remote}/{names[str(Path(mount['source']).resolve())]}"
                    mount["bind"] = {**mount.get("bind", {}), "create_host_path": False}
        return Plan(deployment, target, identity, str(folder),
                    {"compose": config, "files": files, "remote_directory": remote, "inputs": names})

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
            ids = command(_planned_docker(plan, kind, "ls", *flags, "-q", "--filter", f"label={PROJECT}={plan.id}")).split()
            found[kind] = output(_planned_docker(plan, kind, "inspect", *ids)) if ids else []
            for item in found[kind]:
                labels = (item["Config"] if kind == "container" else item).get("Labels") or {}
                key = labels.get(f"com.docker.compose.{kind if kind != 'container' else 'service'}")
                group = {"container": "services", "network": "networks", "volume": "volumes"}[kind]
                if labels.get(OWNER) != plan.id or labels.get(PROJECT) != plan.id or key not in plan.payload["compose"].get(group, {}):
                    raise ValueError("Docker found a resource that does not belong to this deployment")
        return found

    def _run(self, plan, *args, timeout=40):
        env = ("--env-file", "/dev/null") if plan.target.remote else ()
        return command(_compose(plan.target, plan.directory, plan.id, *env, "-f", "-", *args, endpoint=_endpoint(plan)),
                       data=json.dumps(_escape(plan.payload["compose"]), ensure_ascii=False), timeout=timeout)

    def start(self, plan):
        self._owned(plan)
        if any(_digest(Path(path)) != digest for path, digest in plan.payload["files"].items()):
            raise ValueError("A mounted file changed. Plan the deployment again.")
        if plan.target.remote and plan.payload["inputs"]:
            ssh_docker.stage(plan.identity["endpoint"], plan.payload["remote_directory"],
                             ssh_docker.files_for(Path(plan.directory), plan.payload["inputs"], plan.payload["files"]))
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
        return command(_planned_docker(plan, "logs", "--tail", "100", ids[0]), logs=True)

    def stop(self, plan):
        found = self._owned(plan)
        ids = [i["Id"] for i in found["container"] if i["State"]["Running"]]
        if ids:
            command(_planned_docker(plan, "container", "stop", *ids), timeout=120)
        if plan.target.remote:
            ssh_docker.close_tunnels(plan.id)

    def remove(self, plan, expected):
        found = self._owned(plan)
        ids = {kind: sorted(i.get("Id") or i["Name"] for i in rows) for kind, rows in found.items()}
        if ids != expected:
            raise ValueError("Runtime resources changed. Review removal again.")
        if any(i["State"]["Running"] for i in found["container"]):
            raise ValueError("Stop the deployment before removing it")
        for kind in KINDS:
            if ids[kind]:
                command(_planned_docker(plan, kind, "rm", *ids[kind]), timeout=120)
        if plan.target.remote:
            ssh_docker.close_tunnels(plan.id)
            ssh_docker.clear(plan.identity["endpoint"], plan.payload["remote_directory"], plan.payload["inputs"].values())
