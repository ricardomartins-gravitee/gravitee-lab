"""Expose private playground sandboxes through the existing Lab state and actions.

The shared project keeps its own service keys. Private services get stable UI keys;
commands resolve them back to a verified playground project before reaching Docker.
"""

import copy
import hashlib

from .. import paths
from ..catalogs import independent, runtime_clones, runtime_storage
from ..docker import compose, storage
from ..docker.jobs import JOBS
from ..gravitee import frames
from ..library import layers, model, playgrounds, project as library_project, runtime_settings
from . import personas


def selected(pid):
    return runtime_settings.mode(pid) == "independent"


def project_for(project, pid):
    source = runtime_settings.source(pid)
    if source == pid:
        return project
    unit = layers.lookup(project, "playground", source)
    return {**project, "playgrounds": {**project["playgrounds"], pid: {**unit, "id": pid,
            "name": runtime_settings.instances()[pid]["name"]}}}


def _snapshot(pid):
    def read():
        rows = independent.containers(pid) if independent.read(pid) else {}
        return independent.describe(pid, rows=rows), rows
    return compose.CACHE.get(f"local:independent:{paths.ROOT}:{pid}", 1, read)


def info(pid):
    return _snapshot(pid)[0]


def _states(rows, value, job=None):
    return {key: model.service_state({"state": row.get("State"), "exit_code": row.get("ExitCode"),
                                     "health": row.get("Health")} if row else None, key in value["oneshots"], bool(job and not job.get("done")))
            for key in value["services"] for row in [rows.get(key, {})]}


def _groups(project, pid, value, services):
    """Partition captured services, never another sandbox's current containers."""
    remaining = set(value["services"])
    result = []
    for group in [*project.get("groups", []), {"id": "other-services", "name": "Other services", "services": sorted(remaining)}]:
        names = [name for name in group["services"] if name in remaining]
        if not names:
            continue
        remaining.difference_update(names)
        keys = [independent.service_key(pid, name) for name in names]
        folded = [services[independent.service_key(pid, name)]["state"] for name in names
                  if not (value.get("initialized") and name in value["oneshots"]
                          and services[independent.service_key(pid, name)]["state"]["key"] == "absent")]
        state = model.fold(folded, value.get("active", False), None)
        if all(services[key]["state"]["key"] == "unknown" for key in keys):
            state = {"key": "unknown", "label": "Unavailable", "running": False}
        result.append({"id": independent.service_key(pid, group["id"]), "name": group["name"], "services": keys,
                       "state": state,
                       "product": None, "version": "", "note": "", "brings": [], "recreates": [], "runtime": pid})
    return result


def _service_entries(pid, value, rows, available=True, job=None, fallback=None):
    states = _states(rows, value, job)
    result = {}
    for name, spec in value["services"].items():
        key = independent.service_key(pid, name)
        display = spec.get("display") or (fallback or {}).get(name) or {}
        entry = {field: display.get(field) for field in model.SERVICE_KEYS}
        label = runtime_settings.instances().get(pid, {}).get("name", pid)
        entry.update(label=spec["label"], name=f"{spec['label']} ({label})", image=spec["image"], on=True, behind=False,
                     running_tag=None, uptime=model.uptime(rows.get(name, {}).get("Status")) if available else "",
                     container=rows.get(name, {}).get("Name") or f"{value['project']}-{name}-1",
                     state=states[name] if available else {"key": "unknown", "label": "Unavailable", "running": False},
                     ports=spec.get("ports", []), targets=spec.get("targets", {}),
                     note="", note_tone="", note_title="", note_target=None, note_file=None, brings=[], recreates=[],
                     owner={"kind": "playground", "id": pid, "name": label},
                     runtime={"id": pid, "service": name})
        if name in value["oneshots"]:
            entry["role"] = "seed"
        result[key] = independent.rewrite(entry, value["ports"])
    return result


def _scope_links(body, project, pid, value, entries, section):
    """Add consoles of prepared sandboxes that the status model has not listed."""
    existing = {link["service"] for link in body.get("links", [])}
    for link in project.get("links", []):
        if link["service"] not in value["services"]:
            continue
        key = independent.service_key(pid, link["service"])
        if key not in existing:
            copied = independent.rewrite(link, value["ports"])
            body.setdefault("links", []).append({**copied, "service": key, "section": section,
                "port": value["ports"].get(str(link.get("port")), link.get("port")), "up": entries[key]["state"]["running"]})


def _scopes(body, project, instances):
    """Container inspection uses saved definitions even with Docker or the source catalog unavailable."""
    available = not body.get("docker", {}).get("error")
    body["runtime_scopes"] = {}
    for pid, instance in instances.items():
        scope = {"id": pid, "name": instance["name"], "playground": instance["playground"],
                 "playground_name": project["playgrounds"].get(instance["playground"], {}).get("name") or instance["playground"],
                 "source": instance["playground"] in project["playgrounds"], "prepared": False,
                 "initialized": False, "running": False, "active": False, "services": [], "groups": [], "problem": None}
        body["runtime_scopes"][pid] = scope
        try:
            value = independent.read(pid)
            if not value:
                continue
            runtime, rows = _snapshot(pid) if available else (independent.describe(pid, rows={}), {})
            entries = _service_entries(pid, value, rows, available, body.get("job"), body["services"])
            body["services"].update(entries)
            scope.update(prepared=True, initialized=bool(value.get("initialized")), running=runtime["running"],
                         active=runtime["on"], services=list(entries), groups=_groups(project, pid, value, entries),
                         problem=independent.INCOMPLETE_SANDBOX if value.get("clone_pending") else None)
            _scope_links(body, project, pid, value, entries, instance["name"])
        except (OSError, ValueError, KeyError, compose.ComposeError) as error:
            scope["problem"] = str(error)
    return body


def group_action(project, pid, gid, operation):
    value = independent.read(pid)
    if not selected(pid) or not value:
        raise paths.NotFound("No such sandbox group")
    entries = _service_entries(pid, value, {})
    group = next((group for group in _groups(project, pid, value, entries) if group["id"] == gid), None)
    if group is None:
        raise paths.NotFound("No such sandbox group")
    names = [name for name in value["services"] if independent.service_key(pid, name) in group["services"]]
    return independent.service_group(pid, names, operation, gid, group["name"])


def _overlay(body, project):
    for item in body.get("playgrounds", []):
        pid = item["id"]
        mode = runtime_settings.mode(pid)
        item["runtime"] = {"mode": mode}
        if selected(pid):
            parent = runtime_settings.source(pid)
            item["runtime"].update(parent=parent, parent_name=project["playgrounds"][parent]["name"])
        if mode != "independent":
            continue
        value = independent.read(pid)
        runtime, rows = _snapshot(pid) if not body.get("docker", {}).get("error") else (independent.describe(pid, rows={}), {})
        item["runtime"].update(runtime)
        _runtime_actions(body, item, project, pid, value, rows, runtime)
    return body


def _start_hold(wait, value, unit):
    if wait:
        return wait
    if value and value.get("clone_pending"):
        return independent.INCOMPLETE_SANDBOX
    return "The playground is blocked" if unit.get("blocked") else None


def _reseed_action(running, reason):
    return {"enabled": running and not reason, "reason": reason or (None if running else "Start it first")}


def _runtime_actions(body, item, project, pid, value, rows, runtime):
    running, active = runtime["running"], runtime["on"]
    states = _states(rows, value, body.get("job")) if value else {}
    state = _runtime_state(body.get("job"), pid, value, states, active)
    unit = project["playgrounds"][pid]
    reason = _start_hold(body.get("wait"), value, unit)
    has_seed = unit.get("seed")
    reseed = _reseed_action(running, reason) if has_seed else None
    item.update(on=active, up=state["key"] == "running", state=state,
                note="Sandbox", note_title="Its own platform, storage and ports", note_tone="",
                note_target=None, note_file=None, note_causes=[],
                brings=[], recreates=[], addons=[], setups=[],
                created=independent.created(pid), secondary={"do": "stop", "label": "Turn off", "enabled": True,
                    "reason": None, "dialog": None} if active and not running else None,
                action={"do": "stop" if running else "start", "label": "Stop" if running else "Start",
                        "enabled": not reason, "reason": reason, "dialog": None},
                stop={"stops": [], "turns_off": [], "keeps": [], "delete": {"enabled": running, "reason": None}
                      if has_seed else None},
                reseed=reseed)
    if body.get("docker", {}).get("error"):
        item["state"] = {"key": "unknown", "label": "Unavailable", "running": False}
    if active:
        item["held"] = {**(item.get("held") or {}), "delete": "Stop this sandbox first"}
    if value:
        _runtime_links(body, item, project, pid, value, rows, states)
    else:
        item.update(links=[], tabs=[], services=[], apps=[])
        if item.get("terminal"):
            item["terminal"]["up"] = False


def _runtime_state(job, pid, value, states, active):
    changing = job or {}
    verb = changing.get("verb") if changing.get("key") == f"playground:{pid}" and not changing.get("done") else None
    folded = [state for key, state in states.items() if not (value and value.get("initialized")
              and key in value["oneshots"] and state["key"] == "absent")]
    return model.fold(folded, active, verb)


def _runtime_links(body, item, project, pid, value, rows, states):
    entries = _service_entries(pid, value, rows, not body.get("docker", {}).get("error"), body.get("job"), body["services"])
    body["services"].update(entries)
    own = list(entries)
    item["services"] = own
    item["apps"] = [independent.service_key(pid, key) for key in value["services"] if key not in value["oneshots"]]
    item["links"] = [independent.rewrite(link, value["ports"]) for link in project["links"]
                     if link["service"] in value["services"]]
    for link in item["links"]:
        link["port"] = value["ports"].get(str(link.get("port")), link.get("port"))
        link["up"] = states.get(link["service"], {}).get("running", False)
        link["service"] = independent.service_key(pid, link["service"])
    body.setdefault("links", []).extend({**link, "section": item["name"] + " (sandbox)"} for link in item["links"])
    tabs = independent.rewrite(frames.declared(project, pid), value["ports"])
    for tab in tabs:
        if tab.get("persona"):
            tab["persona"] = persona_key(pid, tab["persona"])
    item["tabs"] = [{**tab, "service": independent.service_key(pid, tab["service"]),
                     "up": states.get(tab["service"], {}).get("running", False),
                     "state": states.get(tab["service"]) or model.service_state(None, False, False)} for tab in tabs]
    if item.get("terminal"):
        item["terminal"].update(up=states.get(project["playgrounds"][pid]["terminal"], {}).get("running", False))

def check(project, pid, operation="start"):
    unit = layers.lookup(project, "playground", runtime_settings.source(pid))
    blocked = None
    try:
        dialog = independent.plan(pid) if operation == "start" else independent.change_plan(pid, operation)
        checks = [{"name": "Sandbox", "state": "ok", "detail": "Own platform, data and ports"}]
    except (ValueError, compose.ComposeError) as error:
        dialog = None
        blocked = str(error)
        checks = [{"name": "Sandbox", "state": "warn", "detail": blocked}]
    if operation != "update":
        checks += playgrounds._host_checks(unit)
        checks += playgrounds._license_checks(project, unit, {})
    return {"checks": checks, "dialog": dialog, "blocked": blocked}


def create(project, pid, body):
    # A new child is stopped and unprepared: its first Start captures private inputs.
    if JOBS.current and not JOBS.current.done:
        raise RuntimeError("Wait for the current job before creating a sandbox")
    layers.lookup(project, "playground", pid)
    if selected(pid):
        raise ValueError("Create sandboxes inside the source playground")
    mode = body.get("mode", "fresh")
    if mode not in ("fresh", "clone"):
        raise ValueError("Choose Fresh from playground or Clone sandbox")
    source = body.get("source")
    if mode == "clone":
        if not isinstance(source, str) or runtime_settings.source(source) != pid:
            raise ValueError("Clone only a sandbox of this playground")
        runtime_clones.check(source)
    if mode == "fresh":
        independent.plan(pid, refresh=True)  # A snapshot uses its captured configuration.
    created = runtime_settings.create(pid, body.get("name"))
    if mode == "clone":
        try:
            created["job"] = runtime_clones.create(project, source, created["id"]).summary()
        except Exception:
            runtime_settings.forget(created["id"])
            raise
    return created


def creation_options(project, pid):
    layers.lookup(project, "playground", pid)
    if selected(pid):
        raise ValueError("Create sandboxes inside the source playground")
    sources = [{"id": pid, "name": "Shared"}, *[{"id": rid, "name": row["name"]}
               for rid, row in runtime_settings.instances().items() if row["playground"] == pid]]
    return {"sources": [{**row, "reason": runtime_clones.reason(row["id"]),
                         "private": runtime_settings.mode(row["id"]) == "independent"} for row in sources]}


def action(project, pid, operation, body=None):
    layers.lookup(project, "playground", runtime_settings.source(pid))
    if not selected(pid):
        raise ValueError("This playground uses Shared Lab")
    body = body or {}
    if body.get("place") not in (None, "machine"):
        raise ValueError("A sandbox runs only on this machine")
    published_seeder = project.get("published_seeder")
    if operation in ("start", "apply", "update"):
        if (independent.read(pid) or {}).get("clone_pending"):
            raise ValueError(independent.INCOMPLETE_SANDBOX)
        result = check(project, pid, operation=operation)
        if result["blocked"] is not None:
            raise ValueError(result["blocked"])
        if operation == "start":
            return independent.start(pid, published_seeder=published_seeder)
        return {"apply": independent.apply, "update": independent.update}[operation](pid)
    if operation == "stop":
        return independent.stop(pid, remove=bool(body.get("remove")), published_seeder=published_seeder)
    if operation == "reseed":
        return independent.reseed(pid, published_seeder=published_seeder)
    if operation == "restart":
        return independent.restart(pid)
    raise ValueError("Unknown sandbox action")


def services(project):
    # Logs and service actions use the same verified container identities as the state.
    body = {"playgrounds": [], "services": copy.deepcopy(project["services"])}
    for pid in runtime_settings.instances():
        if not independent.read(pid):
            continue
        value, rows = independent.read(pid), independent.containers(pid)
        for key in value["services"]:
            ui_key = independent.service_key(pid, key)
            body["services"][ui_key] = {**project["services"].get(key, {}),
                "container": rows.get(key, {}).get("Name") or f"{value['project']}-{key}-1"}
    return body["services"]


def view(project, pid):
    project = project_for(project, pid)
    value = independent.read(pid)
    if not value:
        if selected(pid):
            raise ValueError("Start this sandbox before opening its consoles")
        return project
    return independent.rewrite(project, value["ports"])


def persona_key(pid, persona):
    return independent.service_key(pid, hashlib.sha256(persona.encode()).hexdigest()[:16])


def persona_api(persona):
    """Resolve private personas only through declared tabs; an unknown private key never uses the shared API."""
    if not persona.startswith("runtime-"):
        return personas.API
    project = library_project.load()
    for pid in runtime_settings.instances():
        if runtime_settings.source(pid) not in project["playgrounds"]:
            continue
        value = independent.read(pid)
        if not value:
            continue
        if any(tab.get("persona") and persona_key(pid, tab["persona"]) == persona for tab in frames.declared(project, runtime_settings.source(pid))):
            port = value["ports"].get(str(personas.API[1]))
            return (personas.API[0], port) if port else None
    return None


def _hold_used_items(body):
    for item in [*body.get("addons", []), *body.get("setups", []), *body.get("playgrounds", [])]:
        try:
            held = runtime_settings.holds(item.get("kind", "playground"), item["id"])
        except ValueError as error:
            problem = {"file": independent.FOLDER, "message": str(error), "editable": False}
            if problem not in body.setdefault("problems", []):
                body["problems"].append(problem)
            held = True
        if held:
            item["held"] = {**(item.get("held") or {}), "delete": "Stop the sandbox using this item first"}


def overlay(body, project):
    _hold_used_items(body)
    originals = {item["id"]: item for item in body.get("playgrounds", [])}
    try:
        instances = runtime_settings.instances()
    except ValueError as error:
        body.setdefault("problems", []).append({"file": runtime_settings.FILE, "message": str(error), "editable": False})
        return body
    for rid, instance in instances.items():
        parent = originals.get(instance["playground"])
        if parent:
            item = copy.deepcopy(parent)
            item.update(id=rid, name=instance["name"], personal=False, settings=[], deployed=[], deploys_to=[],
                        twin=None, first_start=None)
            body["playgrounds"].append(item)
    for item in body.get("playgrounds", []):
        try:
            _overlay({**body, "playgrounds": [item]}, project_for(project, item["id"]))
        except (OSError, ValueError, KeyError, compose.ComposeError) as error:
            body.setdefault("problems", []).append({"file": runtime_settings.FILE, "message": str(error), "editable": False})
            item["runtime"] = {"mode": "independent", "error": str(error)}
            item["action"] = {"do": "start", "label": "Start", "enabled": False, "reason": str(error), "dialog": None}
            item["reseed"] = None
    return _scopes(body, project, instances)


def listing(project, fresh=False, playground=None, available=True, measure=False):
    """The sandbox inventory, with disk and CPU measurements only when asked."""
    if playground is not None:
        layers.lookup(project, "playground", playground)
    records, problems = runtime_storage.known()
    prepared = dict(records)
    instances = runtime_settings.instances()
    ids = set(prepared) | set(instances)
    if playground is not None:
        ids = {rid for rid in ids if runtime_settings.source(rid) == playground}
    measure = available and (measure or fresh)
    try:
        usage = storage.usage(fresh=fresh) if measure else {"volumes": {}, "shared": []}
    except (OSError, ValueError, compose.ComposeError) as error:
        usage = {"volumes": {}, "shared": []}
        problems.append({"file": "Docker storage", "message": str(error)})
    names = {rid: instances.get(rid, {}).get("name") or (prepared.get(rid) or {}).get("label") or rid for rid in ids}
    rows = []
    for pid in sorted(ids, key=lambda rid: (runtime_settings.source(rid), names[rid].casefold(), rid)):
        record = prepared.get(pid)
        parent = runtime_settings.source(pid)
        value = _read_inventory(pid, record, problems, available, measure)
        rows.append(_inventory_row(pid, parent, names[pid], project["playgrounds"].get(parent), record,
                                   value, pid in instances, available))
    running = [c["name"] for row in rows for c in row["containers"] if c["state"] == "running"]
    try:
        samples = storage.load(running) if measure and running else {}
    except (OSError, ValueError, compose.ComposeError) as error:
        samples = {}
        problems.append({"file": "Docker stats", "message": str(error)})
    for row in rows:
        _finish_inventory_row(row, prepared.get(row["id"]) or {}, usage, samples, available, measure)
    return {"default": "shared", "available": available, "runtimes": rows, "shared_storage": usage["shared"] if playground is None else [], "problems": problems}


def _read_inventory(pid, record, problems, available, measure):
    value = {"resources": {"containers": [], "volumes": [], "networks": []}, "local": None, "error": None, "running": False}
    try:
        if record and available:
            value = runtime_storage.inventory(pid, measure=measure)
        elif available and (independent.folder(pid).exists() or any(storage.resources(independent.name(pid)).values())):
            value["error"] = "An incomplete sandbox has private resources; cleanup is held"
    except (OSError, ValueError, compose.ComposeError) as error:
        value["error"] = str(error)
    damaged = next((problem["message"] for problem in problems if problem["file"] ==
                    (independent.folder(pid) / "runtime.json").relative_to(paths.ROOT).as_posix()), None)
    if damaged:
        value["error"] = damaged
    return value


def _inventory_cleanup(record, value, has_definition, available):
    resources = value["resources"]
    reason = value["error"]
    if not reason:
        if not available:
            reason = "Docker is not reachable"
        elif value["running"]:
            reason = "Stop this sandbox before cleanup"
        else:
            reason = None
    has_containers = resources["containers"] or resources["networks"]
    return {"containers": {"enabled": bool(record and not reason and has_containers),
                           "reason": reason or (None if has_containers else "Containers already removed")},
            "data": {"enabled": bool(record and not reason), "reason": reason or (None if record else "Not started yet")},
            "delete": {"enabled": has_definition and not reason,
                       "reason": reason or (None if has_definition else "Unknown sandbox definition")}}


def _inventory_row(pid, parent, name, unit, record, value, has_definition, available):
    saved = record or {}
    snapshot = saved.get("snapshot") or {}
    references = snapshot.get("references") or {}
    resources = value["resources"]
    incomplete = independent.INCOMPLETE_SANDBOX if saved.get("clone_pending") else None
    return {"id": pid, "name": name,
            "playground": parent, "playground_name": (unit or {}).get("name") or parent,
            "mode": "independent", "selected": True, "prepared": bool(record), "initialized": bool(saved.get("initialized")),
            "source": unit is not None,
            "containers": resources["containers"], "volumes": resources["volumes"],
            "local_bytes": value["local"]["bytes"] if value["local"] else None,
            "folder": independent.folder(pid).relative_to(paths.ROOT).as_posix() if record else None,
            "problem": value["error"] or incomplete,
            "versions": (saved.get("tested") or {}).get("versions", {}),
            "images": [{"service": key, "id": image, "reference": references.get(key) or ""}
                       for key, image in sorted(snapshot.get("images", {}).items())],
            "ports": sorted({str(port) for spec in saved.get("services", {}).values() for port in spec.get("ports", [])}),
            "prepared_at": saved.get("prepared_at"),
            "active": bool(saved.get("active")),
            "cleanup": _inventory_cleanup(record, value, has_definition, available)}


def _inventory_service_state(status):
    if not status:
        key = "absent"
    elif status in ("exited", "created"):
        key = "stopped"
    else:
        key = "running" if status == "running" else "issue"
    return {"key": key, "label": status.capitalize() if status else "Not created", "running": status in runtime_storage.RUNNING}


def _inventory_services(row, record):
    specs = record.get("services", {})
    containers = {c["service"]: c for c in row["containers"]}
    for key in sorted(set(specs) | set(containers)):
        spec, container = specs.get(key, {}), containers.get(key, {})
        # Docker omits published bindings after Stop. Captured assignments still belong to the service.
        ports = container.get("ports") or spec.get("ports", [])
        actual = [{name: c[name] for name in ("name", "state")} for c in row["containers"] if c["service"] == key]
        display = spec.get("display") or spec
        yield {"id": key, "label": spec.get("label") or key,
               "key": independent.service_key(row["id"], key) if row["id"] else key,
               "role": "seed" if key in record.get("oneshots", []) else display.get("role"),
               "on": True, "ports": sorted({str(port) for port in ports}), "containers": actual,
               "image": spec.get("image", ""), "tag": display.get("tag", ""), "built": bool(display.get("built")),
               "state": _inventory_service_state(container.get("state"))}


def _measure_inventory_row(row, volumes, samples, measure):
    sizes = [volumes.get(v["name"]) for v in row["volumes"]]
    row["volume_bytes"] = sum(sizes) if measure and not row["problem"] and all(size is not None for size in sizes) else None
    each = [samples.get(c["name"]) for c in row["containers"] if c["state"] == "running"]
    sampled = measure and all(s is not None for s in each)
    row["cpu_percent"] = round(sum(s["cpu_percent"] for s in each), 1) if sampled else None
    row["memory_bytes"] = sum(s["memory_bytes"] for s in each) if sampled else None


def _finish_inventory_row(row, record, usage, samples, available, measure):
    row["services"] = list(_inventory_services(row, record))
    row["ports"] = sorted({port for service in row["services"] for port in service["ports"]})
    row["running"] = sum(c["state"] in runtime_storage.RUNNING for c in row["containers"])
    if not available:
        row["state"] = "Unavailable"
    elif row["running"]:
        row["state"] = "Running"
    else:
        row["state"] = "Stopped" if row["prepared"] else "Not started"
    _measure_inventory_row(row, usage["volumes"], samples, measure)
    row["volumes"] = [{"name": v["name"], "bytes": usage["volumes"].get(v["name"])} for v in row["volumes"]]
    row["containers"] = [{key: c[key] for key in ("name", "service", "state", "ports")} for c in row["containers"]]
    if not available:
        row.update(volume_bytes=None, cpu_percent=None, memory_bytes=None)
        for entry in row["services"]:
            entry["state"] = {"key": "unknown", "label": "Unavailable", "running": False}


def cleanup(pid, body):
    operation = body.get("operation")
    if body.get("check") is True:
        return runtime_storage.preview(pid, operation)
    return runtime_storage.cleanup(pid, operation, body.get("fingerprint"))


def managed_action(project, pid, operation):
    # Source can disappear after an update or an external edit. Its private runtime must still be stoppable.
    if operation == "stop" and independent.read(pid):
        return independent.stop(pid)
    return action(project, pid, operation)
