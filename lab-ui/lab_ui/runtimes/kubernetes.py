"""Deploy native Kubernetes objects into an explicitly chosen namespace."""

from dataclasses import replace
import hashlib
import json
from pathlib import Path

from .model import OWNER, Plan, Provider, command, name, output

# Only namespaced objects used by the first deployment. No namespace deletion, CRDs or cluster roles.
RESOURCES = {
    ("v1", "ConfigMap"): "configmaps",
    ("v1", "Service"): "services",
    ("v1", "PersistentVolumeClaim"): "persistentvolumeclaims",
    ("apps/v1", "Deployment"): "deployments",
    ("apps/v1", "StatefulSet"): "statefulsets",
    ("batch/v1", "Job"): "jobs",
}
CONTROLLERS = ("Deployment", "StatefulSet")
WORKLOADS = (*CONTROLLERS, "Job")
ORDER = {key: i for i, key in enumerate(RESOURCES)}
GROUPED = {"apps/v1": "apps", "batch/v1": "batch"}


def _kubectl(target, *args):
    return ["kubectl", "--kubeconfig", target.kubeconfig, "--context", target.context, "--namespace", target.namespace, *args]


def _type(obj):
    return obj["apiVersion"], obj["kind"]


def _route(target, obj):
    version, kind = _type(obj)
    parent = "/api/v1" if version == "v1" else f"/apis/{version}"
    return f"{parent}/namespaces/{target.namespace}/{RESOURCES[(version, kind)]}/{obj['metadata']['name']}"


def _resource(obj):
    api, kind = _type(obj)
    key = RESOURCES[(api, kind)]
    return key if api == "v1" else key + "." + GROUPED[api]


def _documents(file):
    if not file.is_file() or file.is_symlink():
        raise ValueError("This bundle has no kubernetes.json")
    value = json.loads(file.read_text(encoding="utf-8"))
    if isinstance(value, dict) and value.get("kind") == "List":
        value = value.get("items")
    if not isinstance(value, list) or not value or not all(isinstance(obj, dict) for obj in value):
        raise ValueError("kubernetes.json must contain a nonempty list of native Kubernetes objects")
    return value


def _objects(directory, target, deployment):
    objects = []
    names = set()
    for obj in _documents(directory / "kubernetes.json"):
        key = (obj.get("apiVersion"), obj.get("kind"))
        meta = obj.get("metadata")
        if key not in RESOURCES or not isinstance(meta, dict):
            raise ValueError("The bundle contains an unsupported Kubernetes object")
        obj_name = name(meta.get("name"))
        identity = (*key, obj_name)
        if (identity in names or meta.get("namespace", target.namespace) != target.namespace
                or any(k in meta for k in ("generateName", "uid", "resourceVersion", "ownerReferences", "finalizers"))
                or "status" in obj):
            raise ValueError("Use unique fixed names for new objects in the target namespace")
        names.add(identity)
        meta["namespace"] = target.namespace
        meta.setdefault("labels", {})[OWNER] = deployment
        if obj["kind"] == "Service":
            spec = obj["spec"]
            if (spec.get("type", "ClusterIP") != "ClusterIP" or spec.get("externalIPs")
                    or any(p.get("nodePort") for p in spec.get("ports", []))):
                raise ValueError("Use ClusterIP Services and a loopback port forward")
            if not spec.get("selector"):
                raise ValueError("A Service must select a workload in this deployment")
            spec["selector"][OWNER] = deployment
        if obj["kind"] in CONTROLLERS:
            if obj["spec"].get("volumeClaimTemplates"):
                raise ValueError("List persistent volume claims explicitly so they can be cleaned up")
            selector = obj["spec"].get("selector")
            if not isinstance(selector, dict) or not selector:
                raise ValueError("A workload needs an explicit selector")
            selector.setdefault("matchLabels", {})[OWNER] = deployment
        if obj["kind"] in WORKLOADS:
            template = obj["spec"]["template"]
            template.setdefault("metadata", {}).setdefault("labels", {})[OWNER] = deployment
            pod = template["spec"]
            if (any(pod.get(k) for k in ("hostNetwork", "hostPID", "hostIPC", "nodeName"))
                    or any("hostPath" in vol for vol in pod.get("volumes", []))
                    or any(c.get("securityContext", {}).get("privileged")
                           for kind in ("containers", "initContainers") for c in pod.get(kind, []))):
                raise ValueError("A Kubernetes workload requests host access")
        if obj["kind"] == "PersistentVolumeClaim" and obj["spec"].get("volumeName"):
            raise ValueError("The bundle cannot claim an existing volume")
        objects.append(obj)
    return sorted(objects, key=lambda obj: ORDER[_type(obj)])


def _kubeconfig(target):
    if not target.context or not target.kubeconfig or not target.namespace:
        raise ValueError("Choose an explicit kubeconfig, context and namespace")
    name(target.namespace)
    path = Path(target.kubeconfig)
    if not path.is_absolute() or not path.is_file():
        raise ValueError("Choose an existing kubeconfig file")
    return path


def _namespace_uid(ns):
    uid = ns.get("metadata", {}).get("uid")
    if not uid:
        raise ValueError("Kubernetes did not identify the namespace")
    return uid


class Kubernetes(Provider):
    label = "Kubernetes"
    capabilities = ("port-forward",)

    def probe(self, target):
        fingerprint = hashlib.sha256(_kubeconfig(target).read_bytes()).hexdigest()
        ns = output(_kubectl(target, "get", "namespace", target.namespace, "-o", "json"))
        return {"kubeconfig": fingerprint, "namespace_uid": _namespace_uid(ns)}

    def check_connection(self, target):
        _kubeconfig(target)
        try:
            config = output(_kubectl(target, "config", "view", "--minify", "--flatten", "--raw", "-o", "json"))
        except RuntimeError as error:
            raise RuntimeError("Couldn't read the Kubernetes context from that kubeconfig") from error
        # Reading the config does not authenticate. Use that exact copy so kubectl cannot load
        # an exec credential helper from a different version of the file after it is checked.
        if any(key in entry["user"] for entry in config.get("users") or [] for key in ("exec", "auth-provider")):
            raise ValueError("Use a kubeconfig without credential plugins to test this connection in the Lab UI")
        try:
            # A direct GET needs no discovery cache and is scoped to the named namespace.
            args = _kubectl(replace(target, kubeconfig="/dev/stdin"), "get", "--raw", f"/api/v1/namespaces/{target.namespace}")
            _namespace_uid(output(args, data=json.dumps(config)))
        except RuntimeError as error:
            raise RuntimeError("Couldn't reach the Kubernetes namespace. Check the cluster, credentials and namespace access") from error

    def plan(self, target, deployment, directory):
        plan = Plan(deployment, target, self.probe(target), str(directory), _objects(directory, target, deployment))
        if self._owned(plan):
            raise ValueError("The deployment already exists")
        return plan

    def preview(self, plan):
        return {"namespace": plan.target.namespace,
                "objects": [{"kind": obj["kind"], "name": obj["metadata"]["name"]} for obj in plan.payload]}

    def _owned(self, plan):
        if self.probe(plan.target) != plan.identity:
            raise ValueError("The Kubernetes target changed since planning")
        found = {}
        for obj in plan.payload:
            obj_name = obj["metadata"]["name"]
            live = output(_kubectl(plan.target, "get", _resource(obj), obj_name, "-o", "json", "--ignore-not-found"))
            if not live:
                continue
            meta = live["metadata"]
            if meta.get("namespace") != plan.target.namespace or meta.get("labels", {}).get(OWNER) != plan.id:
                raise ValueError(f"{obj['kind']} {obj_name} is not owned by this deployment")
            if not meta.get("uid") or meta.get("deletionTimestamp"):
                raise ValueError(f"{obj['kind']} {obj_name} is changing or unidentifiable")
            found[_route(plan.target, obj)] = live
        return found

    def _scale(self, plan, live, replicas):
        if live.get("spec", {}).get("replicas", 1) == replicas:
            return
        meta = live["metadata"]
        command(_kubectl(plan.target, "scale", _resource(live), meta["name"],
                         f"--resource-version={meta['resourceVersion']}", f"--replicas={replicas}"))

    def start(self, plan):
        live = self._owned(plan)
        for obj in plan.payload:
            existing = live.get(_route(plan.target, obj))
            if not existing:
                command(_kubectl(plan.target, "create", "-f", "-"), data=json.dumps(obj))
            elif obj["kind"] in CONTROLLERS:
                self._scale(plan, existing, obj["spec"].get("replicas", 1))

    def inspect(self, plan):
        found = self._owned(plan)
        services = []
        for live in found.values():
            kind = live["kind"]
            if kind not in (*WORKLOADS, "Service"):
                continue
            status = live.get("status", {})
            spec = live.get("spec", {})
            if kind == "Job":
                state = ("completed" if status.get("succeeded", 0) else "failed" if any(
                    c["type"] == "Failed" and c["status"] == "True" for c in status.get("conditions", [])) else "pending")
            elif kind == "Service":
                state = "available"
            else:
                desired = spec.get("replicas", 1)
                state = "stopped" if not desired else "ready" if status.get("readyReplicas", 0) >= desired else "pending"
            ports = [{"port": p["port"], "forward": True} for p in spec.get("ports", [])] if kind == "Service" else []
            services.append({"name": live["metadata"]["name"], "kind": kind, "state": state, "ports": ports})
        return {"services": services, "removes": {key: row["metadata"]["uid"] for key, row in found.items()}}

    def _select(self, plan, service, kinds):
        selected = [obj for obj in self._owned(plan).values() if obj["metadata"]["name"] == service and obj["kind"] in kinds]
        if len(selected) != 1:
            raise ValueError("Choose a uniquely named service in this deployment")
        return selected[0]

    def logs(self, plan, service):
        live = self._select(plan, service, WORKLOADS)
        return command(_kubectl(plan.target, "logs", f"{_resource(live)}/{service}", "--tail=100"), logs=True)

    def forward(self, plan, service, port, local):
        live = self._select(plan, service, ("Service",))
        if port not in [p["port"] for p in live["spec"]["ports"]] or not 1 <= local <= 65535:
            raise ValueError("Choose a declared service port and a valid local port")
        command(_kubectl(plan.target, "port-forward", "--address=127.0.0.1", f"service/{service}", f"{local}:{port}"),
                stream=True, timeout=None)

    def stop(self, plan):
        found = self._owned(plan)
        if any(obj["kind"] == "Job" and not any(c.get("type") in ("Complete", "Failed") and c.get("status") == "True"
                                               for c in obj.get("status", {}).get("conditions", [])) for obj in found.values()):
            raise ValueError("Wait for the deployment's seed Job to finish")
        for obj in found.values():
            if obj["kind"] in CONTROLLERS:
                self._scale(plan, obj, 0)

    def remove(self, plan, expected):
        found = self._owned(plan)
        if {key: obj["metadata"]["uid"] for key, obj in found.items()} != expected:
            raise ValueError("Kubernetes resources changed. Review removal again.")
        if any(obj["kind"] in CONTROLLERS and obj["spec"].get("replicas", 1) for obj in found.values()):
            raise ValueError("Stop the deployment before removing it")
        for route, obj in reversed(list(found.items())):
            delete = {"apiVersion": "v1", "kind": "DeleteOptions", "propagationPolicy": "Foreground",
                      "preconditions": {"uid": obj["metadata"]["uid"]}}
            command(_kubectl(plan.target, "delete", "--raw", route, "-f", "-"), data=json.dumps(delete))
