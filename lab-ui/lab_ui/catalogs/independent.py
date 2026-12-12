"""One private Compose project per named instance, assembled from its playground's dependency closure.

Catalog source stays in place. Writable binds, Compose volumes, networks, built image
names and published ports belong to the sandbox. Its generated configuration is private
and fixed until the sandbox is told to use current Lab and playground settings; stop keeps its data and seed record.
"""

import copy
import hashlib
import json
import os
import re
import shutil
import socket
import stat
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from .. import paths, products
from ..docker import compose, images, seed_image, storage
from ..docker.jobs import JOBS, JobFailed
from ..library import layers, model, plugins, runtime_settings, tested
from . import service as catalog_service, standalone

RUNTIME_RECORD = "runtime.json"
COMPOSE_RECORD = "compose.json"
START_SANDBOX_FIRST = "Start this sandbox first"
INCOMPLETE_SANDBOX = "This clone is incomplete; delete it and create a new sandbox"

FOLDER = ".lab/runtimes"
VERSIONS = "x-gravitee-sandbox-versions"
LOCK = threading.RLock()
LOCAL_URL = re.compile(r"(?P<host>https?://(?:localhost|127\.0\.0\.1)):(?P<port>\d+)(?!\d)")


def folder(pid):
    if not paths.is_id(pid):
        raise paths.NotFound("No such sandbox")
    return paths.ROOT / FOLDER / hashlib.sha256(runtime_settings.key(pid).encode()).hexdigest()[:24]


def name(pid):
    row = runtime_settings.instances().get(pid, {})
    return row.get("project") or runtime_settings.legacy_project(row.get("storage", pid), paths.ROOT.resolve())


def read(pid):
    file = folder(pid) / RUNTIME_RECORD
    if not file.exists():
        return None
    try:
        value = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ValueError("The sandbox record cannot be read") from error
    if not isinstance(value, dict) or type(value.get("schema")) is not int or value.get("schema") != 1 or value.get("id") != runtime_settings.key(pid) or value.get("project") != name(pid):
        raise ValueError("The sandbox record does not match this sandbox")
    if (file.parent / COMPOSE_RECORD).is_file():
        _record_versions(value, _configuration(pid))
    return value


def _record_versions(value, config):
    versions = config.get(VERSIONS, {})
    for key, tag in versions.items():
        if not (key in value["services"] and key in config["services"]):
            continue
        service = value["services"][key]
        service["image"] = config["services"][key]["image"]
        service.setdefault("display", {})["tag"] = tag
    proof = value.get("tested") or {}
    for variable, key in proof.get("services", {}).items():
        if key in versions:
            proof["versions"][variable] = versions[key]


# Skip escaped backslashes: a literal spell-out of a surrogate pair is not a Unicode character.
COMPOSE_UNICODE = re.compile(r"\\\\|(\\u[dD][89aAbB][0-9a-fA-F]{2}\\u[dD][c-fC-F][0-9a-fA-F]{2})")


def _compose_unicode(text):
    """Keep JSON intact but write astral characters directly: Compose's YAML reader rejects UTF-16 surrogate escapes."""
    return COMPOSE_UNICODE.sub(lambda match: json.loads(f'"{match[1]}"') if match[1] else match[0], text)


def _write(file, value):
    file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    text = json.dumps(value, indent=2) + "\n"
    paths.write_atomic(file, _compose_unicode(text) if file.name == COMPOSE_RECORD else text, mode=0o600)


def _repair_compose_unicode(pid):
    """Let Start reuse an older sandbox's saved configuration, even after its first Start was refused."""
    file = folder(pid) / COMPOSE_RECORD
    text = file.read_text(encoding="utf-8")
    fixed = _compose_unicode(text)
    if fixed != text:
        if file.is_symlink() or file.resolve() != paths.ROOT.resolve() / file.relative_to(paths.ROOT):
            raise ValueError("The private sandbox configuration is a link")
        paths.write_atomic(file, fixed, mode=0o600)


def _location(value, previous=None):
    sources = dict((previous or {}).get("sources", {}))
    for kind, uid in value.get("units", []):
        file = Path(paths.unit_file(kind, uid))
        for relative in (Path(*file.parts[:3]), file.parent):
            path = paths.ROOT / relative
            if path.is_dir():
                sources[str(relative)] = str(path.resolve())
    return {"root": str(paths.ROOT.resolve()), "sources": sources}


def remember_locations():
    """Record the current path anchors for sandboxes prepared before relocation support."""
    with LOCK:
        for pid in runtime_settings.instances():
            file = folder(pid) / RUNTIME_RECORD
            if not file.is_file() or file.is_symlink():
                continue
            value = json.loads(file.read_text(encoding="utf-8"))
            if value.get("project") == name(pid) and "location" not in value:
                value["location"] = _location(value)
                _write(file, value)


def _relocation(value):
    before = value.get("location")
    if not before:
        return None
    current = _location(value, before)
    if current == before:
        return None
    paths_to_move = {before["root"]: current["root"], **{
        path: current["sources"][key] for key, path in before["sources"].items()}}
    return current, sorted(paths_to_move.items(), key=lambda pair: len(pair[0]), reverse=True)


def _move_paths(value, mapping):
    if isinstance(value, dict):
        return {_move_paths(key, mapping): _move_paths(item, mapping) for key, item in value.items()}
    if isinstance(value, list):
        return [_move_paths(item, mapping) for item in value]
    if isinstance(value, str):
        for old, new in mapping:
            if value == old or value.startswith(old + "/"):
                return new + value[len(old):]
    return value


def _previous_directory(pid, value):
    if value.get("previous_directory"):
        return Path(value["previous_directory"])
    root = value.get("location", {}).get("root")
    if root and root != str(paths.ROOT.resolve()):
        return Path(root) / folder(pid).relative_to(paths.ROOT)
    return None


def _moved_containers(pid, value, previous):
    current = folder(pid)
    if previous.exists() and previous.resolve() != current.resolve():
        raise ValueError("The original sandbox folder still exists. Move the sandbox instead of copying it.")
    project = name(pid)
    resources = storage.resources(project)
    moved = []
    for row in resources["containers"]:
        directory = row["directory"]
        if row["project"] != project or directory not in (str(previous), str(current)) or row["service"] not in value["services"]:
            raise ValueError("A container does not belong to this sandbox")
        if directory != str(previous):
            continue
        if row["state"] not in ("exited", "created"):
            raise ValueError("Stop the sandbox before moving the Lab")
        moved.append(row)
    _check_moved_resources(project, resources)
    _check_moved_users(resources)
    return moved


def _check_moved_resources(project, resources):
    for kind in ("volumes", "networks"):
        for row in resources[kind]:
            if row["project"] != project or not row["key"] or row["name"] != project + "_" + row["key"]:
                raise ValueError("A Docker resource has ambiguous sandbox ownership")
            if kind == "volumes" and (row["driver"] != "local" or row["options"]):
                raise ValueError("A sandbox volume is not private local storage")


def _check_moved_users(resources):
    containers = {row["id"] for row in resources["containers"]}
    users = storage.network_users(resources["networks"])
    if any((set(row["containers"]) | users[row["id"]]) - containers for row in resources["networks"]):
        raise ValueError("A sandbox network is used by another project")
    for row in resources["volumes"]:
        users = storage.ask("container", "ls", "-aq", "--no-trunc", "--filter", "volume=" + row["name"]).split()
        if set(users) - containers:
            raise ValueError("A sandbox volume is used by another project")


def _relocate(pid, value):
    found = _relocation(value)
    if not found:
        return value
    location, mapping = found
    previous = _previous_directory(pid, value)
    if previous:
        _moved_containers(pid, value, previous)
        value["previous_directory"] = str(previous)
    config = _configuration(pid)
    value["binds"] = _move_paths(value["binds"], mapping)
    value["location"] = location
    # The path transform is idempotent if interrupted after the Compose file is written.
    root = folder(pid)
    _write(root / COMPOSE_RECORD, _move_paths(config, mapping))
    _write(root / RUNTIME_RECORD, value)
    return value


def command(pid, *args):
    # Both -f and -p are explicit: no command can fall back to the shared Lab project.
    value = read(pid)
    if value and value.get("location", {}).get("root", str(paths.ROOT.resolve())) != str(paths.ROOT.resolve()):
        raise ValueError("Start the moved sandbox to reconnect its containers")
    return [*compose.COMPOSE, "--project-directory", str(folder(pid)), "-f", str(folder(pid) / COMPOSE_RECORD),
            "-p", name(pid), *args]


def _port(used):
    for _ in range(100):
        with socket.socket() as tcp, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
            tcp.bind(("127.0.0.1", 0))
            port = tcp.getsockname()[1]
            if port in used:
                continue
            try:
                udp.bind(("127.0.0.1", port))
            except OSError:
                continue
            used.add(port)
            return port
    raise ValueError("No free loopback port could be assigned")


def _loopback(url):
    host = urlsplit(url).hostname if isinstance(url, str) else None
    return host in ("localhost", "127.0.0.1")


def _gateway_url(config):
    """The gateway as another container of this sandbox reaches it. Its published port is for a browser."""
    gateway = config.get("services", {}).get("apim-gateway") or {}
    target = next((port.get("target") for port in gateway.get("ports") or [] if port.get("target")), None)
    return f"http://apim-gateway:{target}" if target else None


def _studio_portal(config):
    """The browser address of the gateway's HTTP listener, only when the sandbox remapped its port."""
    services = config["services"]
    management = (services.get("apim-management-api") or {}).get("environment") or {}
    address = urlsplit(management.get("gravitee_portal_entrypoint") or "")
    if address.scheme != "http" or address.hostname not in ("localhost", "127.0.0.1"):
        return None
    published = str(address.port)
    gateway = services.get("apim-gateway") or {}
    for port in gateway.get("ports") or []:
        target = port.get("target")
        if (target and port.get("protocol", "tcp") == "tcp" and published == str(port.get("published"))
                and published != str(target)):
            return f"{address.scheme}://{address.netloc}", f"http://apim-gateway:{target}"
    return None


def rewrite(value, ports):
    if isinstance(value, dict):
        # These commands run inside the container, where the original ports remain.
        return {key: item if key in ("healthcheck", "io.gravitee.snapshot.flush") else rewrite(item, ports)
                for key, item in value.items()}
    if isinstance(value, list):
        return [rewrite(item, ports) for item in value]
    if isinstance(value, str):
        return LOCAL_URL.sub(lambda match: match["host"] + ":" + str(ports.get(match["port"], match["port"])), value)
    return value


def _copy(source, target):
    if source.is_symlink():
        source = source.resolve(strict=True)
    if source.is_dir():
        _check_copy_tree(source)
        shutil.copytree(source, target, ignore=shutil.ignore_patterns(".git"))
    elif source.is_file() and stat.S_ISREG(source.stat().st_mode):
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
    else:
        raise ValueError("A sandbox bind must name an existing file or folder")



def _check_copy_tree(source):
    # A writable link must never lead back to a source repository or another runtime.
    for parent, dirs, files in os.walk(source, followlinks=False):
        for entry in [*dirs, *files]:
            item = Path(parent) / entry
            if item.is_symlink():
                raise ValueError("A writable sandbox folder contains a link; use a dedicated data folder")
            if not item.is_dir() and not item.is_file():
                raise ValueError("A sandbox cannot copy a socket, device or pipe")


def _mount(source, target, empty=False, refresh=False):
    if target.exists() and refresh:
        if target.is_dir():
            shutil.rmtree(target)
        else:
            target.unlink()
    if target.exists():
        return
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if empty:
        target.mkdir(mode=0o700)
    else:
        _copy(source, target)


def image_reference(record, key, image):
    """The captured registry reference behind a clone's private alias."""
    if image == f"{record['project']}/{key}:clone":
        return (record.get("snapshot") or {}).get("references", {}).get(key)
    return image


def _requirements(gathered, versions):
    required = (gathered["unit"].get("requires") or {}).get("images") or {}
    if required:
        for component in images.components(gathered["found"]):
            wanted = required.get(component["id"])
            if wanted:
                key = component["services"][0]
                actual = versions.get(key, gathered["found"]["services"][key]["tag"])
                if not layers.enough(gathered["unit"], component["id"], actual, wanted):
                    raise ValueError(f"Choose {component['id']} {wanted} or later on Images before preparing this sandbox")
    units = {uid: gathered.get("units", {}).get(kind, {}).get(uid, gathered["unit"] if uid == gathered["unit"]["id"] else {})
             for kind, uid in gathered["nodes"]}
    unset = layers._unset({"addons": {uid: {**unit, "settings": unit.get("settings", [])} for uid, unit in units.items()}})
    if unset:
        raise ValueError("Set the required settings first: " + ", ".join(sorted({key for names in unset.values() for key in names})))


def _sandbox_source(pid, gathered, previous, snapshot):
    if snapshot is not None:
        return copy.deepcopy(snapshot)
    versions = _configuration(pid).get(VERSIONS, {}) if previous and (folder(pid) / COMPOSE_RECORD).is_file() else {}
    _requirements(gathered, versions)
    config = compose.config_json(compose.all_files([gathered["unit"]["file"]]), timeout=60)
    selected = standalone._keep(config, gathered, standalone._products(gathered))
    config["services"] = {key: value for key, value in config["services"].items() if key in selected}
    standalone._without(config["services"], set(gathered["found"]["services"]) - selected)
    if versions:
        config[VERSIONS] = _retain_versions(config["services"], versions)
    return config


def _retain_versions(services, versions):
    kept = {}
    for key, tag in versions.items():
        service = services.get(key, {})
        parts = images.tagged(service.get("image"))
        if parts and not service.get("build"):
            service["image"] = f"{parts[0]}:{tag}"
            kept[key] = tag
    return kept


def _reserved_ports(ports):
    used = {int(port) for port in ports.values()}
    # Reserve different assignments across stopped runtimes so their URLs stay stable.
    for file in (paths.ROOT / FOLDER).glob("*/runtime.json"):
        value = json.loads(file.read_text(encoding="utf-8"))
        used.update(int(port) for port in value.get("ports", {}).values())
    return used


def _service_networks(service):
    old_name = service.pop("container_name", None)
    if (service.get("network_mode") or service.get("volumes_from") or service.get("privileged")
            or service.get("devices") or any(service.get(key) == "host" for key in ("pid", "ipc", "uts"))):
        raise ValueError("Sandboxes require their own networks and mounts")
    if not old_name:
        return
    for key, network in (service.get("networks") or {}).items():
        network = network or {}
        network.setdefault("aliases", []).append(old_name)
        service["networks"][key] = network


def _service_ports(name, service, ports, used):
    published = service.get("ports", [])
    for index, port in enumerate(published):
        original = str(port.get("published") or "0")
        if not original.isdigit():
            raise ValueError("Sandboxes require individual published ports")
        key = original if original != "0" else f"{name}:{index}"
        if key not in ports:
            ports[key] = _port(used)
        port.update(host_ip="127.0.0.1", published=str(ports[key]))
    if len(published) == 1:
        _remember_console_port(service, ports, published[0]["published"])


def _remember_console_port(service, ports, published):
    # A dynamically published source port has no number to replace. Its console declaration supplies the original URL.
    for label, url in service.get("labels", {}).items():
        if not (label.startswith("io.gravitee.console.") and label.endswith(".url")):
            continue
        address = urlsplit(url)
        if address.hostname in ("localhost", "127.0.0.1") and address.port:
            ports.setdefault(str(address.port), int(published))


def _writable_bind(source, real, base, key, directory, allowed, saved, dry_run):
    if not any(base == root or root in base.parents for root in allowed):
        raise ValueError("A writable bind is outside the playground and its dependencies")
    private = directory / "mounts" / key
    target = private / real.relative_to(base)
    recorded = saved.get(str(real))
    if recorded:
        recorded = Path(recorded)
        if not recorded.is_relative_to(directory):
            raise ValueError("A saved sandbox mount escapes its private directory")
        if recorded != target:
            # Older sandboxes stored overlapping mounts separately. Reuse that path to preserve their data.
            base, private = real, recorded
        target = recorded
    empty = ".state" in base.parts or not base.exists()
    if not dry_run:
        _mount(base, private, empty=empty)
        if empty and (source.is_dir() or not source.exists()):
            target.mkdir(parents=True, exist_ok=True, mode=0o700)
    return target


def _sandbox_bind(mount, directory, writable_roots, allowed, saved, dry_run):
    source = Path(mount["source"])
    if source.name == "docker.sock" or (source.exists() and source.is_socket()):
        raise ValueError("Sandboxes cannot mount the host Docker socket")
    real = source.resolve()
    shared = next((root for root in writable_roots if real == root or root in real.parents), None)
    base = shared or real
    key = hashlib.sha256(str(base).encode()).hexdigest()[:24]
    if shared is None and mount.get("read_only"):
        # Copy scripts and configuration before translating any browser URLs they contain.
        target = directory / "inputs" / "binds" / key
        if not dry_run:
            _mount(real, target, refresh=True)
    else:
        target = _writable_bind(source, real, base, key, directory, allowed, saved, dry_run)
    mount["source"] = str(target)
    mount["bind"] = {"create_host_path": False}
    return str(real), str(target)


def _service_mounts(config, service_name, directory, writable_roots, allowed, saved, dry_run):
    service = config["services"][service_name]
    mounts, binds = [], {}
    for index, source in enumerate(service.get("volumes", [])):
        mount = copy.deepcopy(source)
        kind = mount["type"]
        if kind == "bind":
            real, target = _sandbox_bind(mount, directory, writable_roots, allowed, saved, dry_run)
            binds[real] = target
        elif kind == "volume" and not mount.get("source"):
            volume = f"data-{service_name}-{index}"
            config.setdefault("volumes", {})[volume] = {}
            mount["source"] = volume
        elif kind not in ("volume", "tmpfs"):
            raise ValueError("This mount cannot be isolated in a playground sandbox")
        mounts.append(mount)
    service["volumes"] = mounts
    return binds


def _isolate_resources(config):
    for kind in ("networks", "volumes"):
        for spec in config.get(kind, {}).values():
            if not isinstance(spec, dict):
                continue
            if spec.get("driver_opts") or spec.get("driver") not in (None, "local", "bridge"):
                raise ValueError("Sandboxes require local Docker storage and bridge networks")
            spec.pop("name", None)
            spec.pop("external", None)


def _pin_inputs(config, directory, dry_run):
    for kind in ("secrets", "configs"):
        for key, spec in config.get(kind, {}).items():
            if spec.get("external"):
                raise ValueError("Sandboxes cannot use external secrets or configs")
            if not spec.get("file"):
                continue
            target = directory / "inputs" / kind / key
            if not dry_run:
                _mount(Path(spec["file"]), target, refresh=True)
            spec["file"] = str(target)


def _rewrite_input_urls(directory, ports):
    for file in (directory / "inputs").rglob("*"):
        if not file.is_file() or file.stat().st_size > 16 * 1024 * 1024:
            continue
        try:
            text = file.read_text(encoding="utf-8")
        except UnicodeError:
            continue
        updated = rewrite(text, ports)
        if updated != text:
            file.write_text(updated, encoding="utf-8")


def _sandbox_seed(config, seed):
    internal = _gateway_url(config)
    environment = (config["services"].get(seed) or {}).get("environment")
    if internal and isinstance(environment, dict):
        current = environment.get("GATEWAY_INTERNAL_URL")
        if not current or _loopback(current):
            environment["GATEWAY_INTERNAL_URL"] = internal
        if route := _studio_portal(config):
            # Gamma's API-backed tools run inside the gateway and use its internal port.
            environment["SANDBOX_STUDIO_PORTAL_URL"], environment["SANDBOX_STUDIO_GATEWAY_URL"] = route
    _check_seed_addresses(config["services"], seed)


def _check_seed_addresses(services, seed):
    # A seed must address its private platform.
    aliases = set(services)
    for service in services.values():
        for spec in (service.get("networks") or {}).values():
            aliases.update((spec or {}).get("aliases", []))
    for key, value in (services.get(seed, {}).get("environment") or {}).items():
        if key in products.SEED_MANAGEMENT_URLS and value and urlsplit(value).hostname not in aliases:
            raise ValueError(f"{key} must address a service in the sandbox")


def _config(pid, gathered, previous, dry_run=False, snapshot=None):
    config = _sandbox_source(pid, gathered, previous, snapshot)
    project, directory = name(pid), folder(pid)
    config["name"] = project
    config.pop("include", None)
    earlier = previous or {}
    ports = copy.deepcopy(earlier.get("ports", {}))
    used = _reserved_ports(ports)
    binds, built = {}, {}
    writable = {Path(mount["source"]).resolve() for service in config["services"].values()
                for mount in service.get("volumes", []) if mount["type"] == "bind" and not mount.get("read_only")}
    roots = [path for path in writable if not any(parent in writable for parent in path.parents)]
    allowed = [gathered["folder"].resolve(), (paths.ROOT / "certs").resolve(), (paths.ROOT / "plugins").resolve()]
    allowed.extend((paths.ROOT / paths.unit_file(kind, uid)).parent.resolve() for kind, uid in gathered["nodes"])
    for service_name, service in config["services"].items():
        _service_networks(service)
        _service_ports(service_name, service, ports, used)
        binds.update(_service_mounts(config, service_name, directory, roots, allowed, earlier.get("binds", {}), dry_run))
        if service.get("build"):
            old = service.get("image")
            service["image"] = f"{project}/{service_name}:local"
            if old:
                built[old] = service["image"]
        service.get("labels", {}).pop("com.docker.compose.project", None)
    for service in config["services"].values():
        if not service.get("build") and service.get("image") in built:
            service["image"] = built[service["image"]]
    _isolate_resources(config)
    _pin_inputs(config, directory, dry_run)
    if not dry_run:
        _rewrite_input_urls(directory, ports)
    config = rewrite(config, ports)
    _sandbox_seed(config, gathered["unit"].get("seed"))
    return config, ports, binds


def _record(pid, gathered, config, ports, binds, previous=None):
    seed = gathered["unit"].get("seed")
    value = {"schema": 1, "id": runtime_settings.key(pid), "playground": runtime_settings.source(pid),
             "project": name(pid), "ports": ports, "binds": binds,
             "seed": seed, "initialized": bool(previous and previous.get("initialized")),
             "active": bool(previous and previous.get("active")),
             "label": runtime_settings.instances().get(pid, {}).get("name", gathered["unit"]["name"]),
             "prepared_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
             "catalogs": sorted({paths.origin(uid) for _, uid in gathered["nodes"]}),
             "units": [list(node) for node in gathered["nodes"]],
             "oneshots": [key for key in config["services"] if gathered["found"]["services"].get(key, {}).get("oneshot")],
             "services": {key: {"label": service.get("labels", {}).get("io.gravitee.name") or key,
                                 "image": service.get("image", ""),
                                 "display": {field: gathered["found"]["services"].get(key, {}).get(field) for field in model.SERVICE_KEYS},
                                 "ports": [str(port["published"]) for port in service.get("ports", [])],
                                 "targets": {str(port["published"]): str(port["target"]) for port in service.get("ports", [])}}
                          for key, service in config["services"].items()},
             "plugins": {product: {**copy.deepcopy(gathered["found"]["products"][product]), "names": names}
                         for product, names in (gathered["unit"].get("requires", {}).get("plugins") or {}).items()}}
    versions, judged = {}, {}
    for variable in tested.variables(gathered["unit"]):
        saved = layers.saved_setting(gathered["found"], variable)
        if not saved:
            continue
        versions[variable] = saved[0]
        if variable.endswith("_REGISTRY"):
            continue
        service_name = layers.service_of(gathered["found"], variable)[0]
        if service_name in value["services"]:
            judged[variable] = service_name
    value["tested"] = {"versions": versions, "services": judged}
    value["location"] = _location(value)
    for key in ("clone_pending", "cloned_from", "previous_directory"):
        if key in (previous or {}):
            value[key] = previous[key]
    return value


def prepare(pid, refresh=False):
    with LOCK:
        previous = read(pid)
        if previous:
            previous = _relocate(pid, previous)
            if not refresh:
                _repair_compose_unicode(pid)
                return previous
        gathered = standalone._gather(runtime_settings.source(pid))
        catalog_service.preflight(gathered["found"], gathered["nodes"])
        if gathered["unit"].get("blocked") or gathered["unit"].get("needs_catalogs"):
            raise ValueError("; ".join((gathered["unit"].get("blocked") or {}).get("reasons", []))
                             or "The playground needs its catalog dependencies before it can run")
        root = folder(pid)
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        config, ports, binds = _config(pid, gathered, previous)
        value = _record(pid, gathered, config, ports, binds, previous)
        # Compose config already escapes literal dollars for a second read.
        _write(root / COMPOSE_RECORD, config)
        _write(root / RUNTIME_RECORD, value)
        return value


def containers(pid):
    value = read(pid)
    if not value:
        return {}
    rc, out, _ = compose.run([*compose.COMPOSE, "-p", name(pid), "ps", "--all", "--format", "json"],
                               cwd=compose.scratch(), timeout=15)
    if rc:
        raise compose.ComposeError("Docker could not read the sandbox")
    text = out.strip()
    rows = json.loads(text) if text.startswith("[") else [json.loads(line) for line in text.splitlines() if line]
    return {row["Service"]: row for row in rows}


def describe(pid, rows=None):
    value = read(pid)
    if not value:
        return {"mode": "independent", "prepared": False, "initialized": False, "running": False, "on": False, "services": []}
    rows = containers(pid) if rows is None else rows
    running = any(row.get("State") in ("running", "restarting", "paused") for row in rows.values())
    return {"mode": "independent", "prepared": True, "initialized": bool(value.get("initialized")), "running": running, "on": running or value.get("active", False),
            "services": [{"id": key, "label": service["label"], "image": service["image"],
                          "state": rows.get(key, {}).get("State", "absent"),
                          "health": rows.get(key, {}).get("Health", "")} for key, service in value["services"].items()]}


def _wait(pid, job, names=None):
    value = read(pid)
    deadline = time.monotonic() + 600
    while time.monotonic() < deadline:
        if job._canceled:
            raise JobFailed("Canceled")
        rows = containers(pid)
        good = True
        for key in names if names is not None else value["services"]:
            row = rows.get(key, {})
            if key in value["oneshots"]:
                good &= _oneshot_ready(value, key, row)
            else:
                good &= _sandbox_ready(value, key, row)
        if good:
            return
        time.sleep(1)
    raise JobFailed("The sandbox did not become ready within ten minutes")



def _oneshot_ready(value, key, row):
    if value["initialized"] and not row:
        return True   # Container cleanup keeps the completed initialization in its volumes.
    if row.get("State") == "exited" and row.get("ExitCode") not in (None, 0):
        raise JobFailed(f"{value['services'][key]['label']} failed")
    return row.get("State") == "exited" and row.get("ExitCode", 0) == 0


def _sandbox_ready(value, key, row):
    if row.get("State") in ("exited", "dead") or row.get("Health") == "unhealthy":
        raise JobFailed(f"{value['services'][key]['label']} did not start")
    return row.get("State") == "running" and row.get("Health") in (None, "", "healthy")


def _label(pid):
    return runtime_settings.instances().get(pid, {}).get("name", "sandbox")


def _plugins(pid, value, job):
    changed = set()
    for product, target in value["plugins"].items():
        job.step("Prepare required plugins")
        private = value["binds"].get(str((paths.ROOT / target["folder"]).resolve()))
        if not private:
            raise JobFailed("The product's plugin folder is not mounted in this sandbox")
        services = {key: {**spec["display"], "image": spec["image"],
                          "container": f"{value['project']}-{key}-1"} for key, spec in value["services"].items()}
        own_target = {**target, "folder": private,
                      "services": {key: path for key, path in target["services"].items() if key in services}}
        plugin_project = {"services": services, "products": {product: own_target}}
        if plugins.required(job, plugin_project, product, target["names"],
                            lambda keys: job.exec(command(pid, "pull", *keys))):
            changed.update(own_target["services"])
    return changed


def _seed_command(job, pid, seed, repository, *args, remove=False):
    files = seed_image.files(job, repository, seed, args=command(pid)[len(compose.COMPOSE):], remove=remove)
    return [*compose.COMPOSE, *files, *args]


def start(pid, *, published_seeder=None):
    def run(job):
        job.step("Prepare sandbox")
        value = prepare(pid)
        value["active"] = True
        _write(folder(pid) / RUNTIME_RECORD, value)
        if not value["initialized"]:
            _plugins(pid, value, job)
            job.step("Start sandbox platform and apps")
            job.exec(_seed_command(job, pid, value["seed"], published_seeder, "up", "-d", "--build"))
        else:
            lasting = [key for key in value["services"] if key not in value["oneshots"]]
            job.step("Resume sandbox platform and apps")
            previous = _previous_directory(pid, value)
            if previous:
                moved = _moved_containers(pid, value, previous)
                completed = [row["id"] for row in moved if row["service"] in value["oneshots"]]
                recreate = [row["service"] for row in moved if row["service"] in lasting]
                if completed:
                    job.exec(["docker", "container", "rm", *completed])
                if recreate:
                    job.exec(command(pid, "up", "--no-start", "--no-deps", "--no-build", "--pull", "never", "--force-recreate", *recreate))
            job.exec(command(pid, "up", "-d", "--no-deps", *lasting))
        _wait(pid, job)
        _tested(pid, value)
        value["initialized"] = True
        value.pop("previous_directory", None)
        _write(folder(pid) / RUNTIME_RECORD, value)
    return JOBS.start("Start " + _label(pid), [run], key=f"playground:{pid}", verb="start",
                      changes={"start": [["playground", pid]]})



def _configuration(pid):
    return json.loads((folder(pid) / COMPOSE_RECORD).read_text(encoding="utf-8"))


def _running(pid, value):
    return [key for key, row in containers(pid).items() if key in value["services"]
            and key not in value["oneshots"] and row.get("State") in ("running", "restarting")]



def _applying(pid, value, config):
    rows = containers(pid)
    states = {key: model.service_state({"state": row.get("State"), "exit_code": row.get("ExitCode"),
                                       "health": row.get("Health")}, key in value["oneshots"], False)
              for key in value["services"] for row in [rows.get(key, {})]}
    running = {key for key, row in states.items() if row["running"] and key not in value["oneshots"]}
    if not running:
        return []
    failed = {key for key, row in states.items() if row["key"] == "issue" and not row["running"] and key not in value["oneshots"]}
    ready = running | {key for key, row in states.items() if row["key"] == "done"}
    # Match Apply's existing failed-service recovery without starting stopped dependencies or replaying the seed.
    while True:
        alone = {key for key in failed if set(config["services"][key].get("depends_on", ())) - ready - failed}
        if not alone:
            return sorted(running | failed)
        failed -= alone


def _inputs(config, names):
    # A read-only file can change without changing Compose's configuration hash.
    # Compare its contents so Apply recreates its consumers, while writable data never enters this comparison.
    cache = {}
    writable = [Path(mount["source"]) for service in config["services"].values() for mount in service.get("volumes", [])
                if mount["type"] == "bind" and not mount.get("read_only")]
    def digest(file):
        file = Path(file)
        cached = cache.get(str(file))
        if cached is None:
            cached = cache[str(file)] = _input_digest(file)
        return cached

    found = {}
    for key in names:
        service = config["services"][key]
        files = [mount["source"] for mount in service.get("volumes", [])
                 if mount["type"] == "bind" and mount.get("read_only")
                 and not any(Path(mount["source"]).is_relative_to(root) for root in writable)]
        files.extend(_sandbox_references(config, service))
        found[key] = [(file, digest(file)) for file in files]
    return found



def _sandbox_references(config, service):
    for kind in ("secrets", "configs"):
        for spec in service.get(kind, []):
            name = spec if isinstance(spec, str) else spec["source"]
            file = config.get(kind, {}).get(name, {}).get("file")
            if file:
                yield file


def _input_digest(file):
    value = hashlib.sha256()
    entries = sorted(file.rglob("*")) if file.is_dir() else [file]
    for entry in entries:
        name = str(entry.relative_to(file) if entry != file else ".").encode()
        value.update(len(name).to_bytes(8, "big") + name)
        value.update(_input_entry(entry))
    return value.hexdigest()


def _input_entry(entry):
    if entry.is_symlink():
        return b"L" + hashlib.sha256(os.readlink(entry).encode()).digest()
    if entry.is_file():
        contents = hashlib.sha256()
        with entry.open("rb") as stream:
            for block in iter(lambda: stream.read(1 << 20), b""):
                contents.update(block)
        return b"F" + contents.digest()
    return b"D"


def change_plan(pid, operation):
    if operation not in ("apply", "update"):
        raise ValueError("Unknown sandbox settings action")
    value = read(pid)
    if not value:
        raise ValueError(START_SANDBOX_FIRST)
    if value.get("clone_pending"):
        raise ValueError(INCOMPLETE_SANDBOX)
    if not value.get("initialized"):
        raise ValueError("Start this sandbox successfully first")
    if _previous_directory(pid, value):
        raise ValueError("Start the moved sandbox to reconnect its containers")
    running = _running(pid, value)
    if operation == "apply":
        plan(pid, refresh=True)
    elif not running:
        raise ValueError(START_SANDBOX_FIRST)
    return {"starts": [], "stops": [], "turns_off": [], "keeps": [], "independent": True,
            "restarts": [],
            "scope": "Recreates changed running containers and starts failed services when their dependencies are available"
            if running else "Settings take effect on the next Start"}


def apply(pid):
    change_plan(pid, "apply")
    def run(job):
        previous = read(pid)
        previous_config = _configuration(pid)
        running = _applying(pid, previous, previous_config)
        old = _inputs(previous_config, running)
        value = prepare(pid, refresh=True)
        config = _configuration(pid)
        plugins_changed = _plugins(pid, value, job)
        names = [key for key in running if key in value["services"] and key not in value["oneshots"]]
        current = _inputs(config, names)
        changed = [key for key in names if current[key] != old[key] or key in plugins_changed]
        ordinary = [key for key in names if key not in changed]
        if ordinary:
            job.exec(command(pid, "up", "-d", "--no-deps", *ordinary))
        if changed:
            job.exec(command(pid, "up", "-d", "--no-deps", "--force-recreate", *changed))
        if names:
            _wait(pid, job, names)
        else:
            job.lines.append("Settings take effect on the next Start")
    return JOBS.start("Use Lab and playground settings for " + _label(pid), [run], key=f"playground:{pid}", verb="sync",
                      changes={"start": [["playground", pid]]})


def update(pid):
    change_plan(pid, "update")
    def run(job):
        value = read(pid)
        names = _running(pid, value)
        if not names:
            raise JobFailed(START_SANDBOX_FIRST)
        config = _configuration(pid)
        references = _refresh_sandbox_aliases(pid, config, value, job)
        _pull_sandbox_images(pid, config, references, job)
        job.exec(command(pid, "up", "-d", "--no-deps", "--build", *names))
        _wait(pid, job, names)
    return JOBS.start("Update " + _label(pid), [run], key=f"playground:{pid}", verb="update",
                      changes={"start": [["playground", pid]]})


def _refresh_sandbox_aliases(pid, config, value, job):
    snapshot = value.get("snapshot") or {}
    references = {key: ref for key, ref in (snapshot.get("references") or {}).items()
                  if key not in config.get(VERSIONS, {}) or key not in config["services"]
                  or config["services"][key]["image"].startswith(name(pid) + "/")}
    # Clones own their image aliases. Refresh those aliases from their configured references;
    # never retag another runtime's image or substitute today's Shared configuration.
    if any(not config["services"][key]["image"].startswith(name(pid) + "/")
           for key in references if key in config["services"]):
        raise JobFailed("The clone image alias does not belong to this sandbox")
    pulls = sorted({references[key] for key, service in config["services"].items() if key in references
                    and key not in snapshot.get("local", [])
                    and not (value["services"][key].get("display") or {}).get("built")})
    for reference in pulls:
        job.exec(["docker", "pull", reference])
    for key, reference in references.items():
        service = config["services"].get(key)
        if not service:
            continue
        job.exec(["docker", "image", "tag", reference, service["image"]])
    return references


def _pull_sandbox_images(pid, config, references, job):
    direct = [key for key, service in config["services"].items()
              if key not in references and not service.get("build") and service.get("pull_policy") != "never"]
    if direct:
        job.exec(command(pid, "pull", "--ignore-buildable", "--ignore-pull-failures", *direct))


def restart(pid):
    value = read(pid)
    if not value:
        raise ValueError(START_SANDBOX_FIRST)
    names = _running(pid, value)
    if not names:
        raise ValueError(START_SANDBOX_FIRST)
    return JOBS.start("Restart " + _label(pid), [command(pid, "restart", *names)], key=f"playground:{pid}", verb="restart")


def _tested(pid, value):
    proof = value["tested"]
    identities = {variable: compose.image_key({"image": value["services"][key]["image"],
                  "container": f"{value['project']}-{key}-1"}) for variable, key in proof["services"].items()}
    tested.remember(pid, proof["versions"], identities)


def stop(pid, remove=False, *, published_seeder=None):
    value = read(pid)
    if not value:
        raise ValueError("This sandbox has not been started")
    def run(job):
        if remove and value["seed"]:
            job.step("Delete what its seed created")
            job.exec(_seed_command(job, pid, value["seed"], published_seeder,
                                  "run", "--rm", "--no-deps", value["seed"], "--remove", remove=True))
            value["initialized"] = False
            _write(folder(pid) / RUNTIME_RECORD, value)
        job.step("Stop sandbox platform and apps")
        job.exec(command(pid, "stop"))
        value["active"] = False
        _write(folder(pid) / RUNTIME_RECORD, value)
    return JOBS.start("Stop " + _label(pid), [run], key=f"playground:{pid}", verb="stop",
                      changes={"stop": [["playground", pid]]})


def reseed(pid, *, published_seeder=None):
    value = read(pid)
    if not value or not value["seed"] or not describe(pid)["running"]:
        raise ValueError("Start this sandbox before re-seeding")
    phase = "Run the seed"
    def run(job):
        job.step(phase)
        job.exec(_seed_command(job, pid, value["seed"], published_seeder, "run", "--rm", "--no-deps", value["seed"]))
        _tested(pid, value)
    return JOBS.start("Re-seed " + _label(pid), [run], key=f"playground:{pid}", verb="reseed", phases=[phase])


def created(pid):
    value = read(pid)
    if not value:
        return []
    source = (paths.ROOT / paths.unit_folder("playground", runtime_settings.source(pid)) / ".state").resolve()
    target = value["binds"].get(str(source))
    if not target:
        return []
    file = Path(target) / "created.json"
    if not file.exists():
        return []
    if file.is_symlink() or not file.resolve().is_relative_to(folder(pid).resolve()) or file.stat().st_size > 1 << 20:
        raise ValueError("The sandbox seed record is not a regular file")
    rows = json.loads(file.read_text(encoding="utf-8"))
    if not isinstance(rows, list):
        raise ValueError("The sandbox seed record is damaged")
    counts = {}
    for row in rows:
        label = row.get("label") if isinstance(row, dict) else None
        count = row.get("count", 1) if isinstance(row, dict) else None
        if isinstance(label, str) and row.get("id") and type(count) is int and count > 0:
            counts[label] = counts.get(label, 0) + count
    return [{"what": label, "count": count} for label, count in counts.items()]


def plan(pid, refresh=False):
    gathered = standalone._gather(runtime_settings.source(pid))
    catalog_service.preflight(gathered["found"], gathered["nodes"])
    if gathered["unit"].get("blocked") or gathered["unit"].get("needs_catalogs"):
        raise ValueError("; ".join((gathered["unit"].get("blocked") or {}).get("reasons", []))
                             or "The playground needs its catalog dependencies before it can run")
    previous = read(pid)
    config = _config(pid, gathered, previous, dry_run=True)[0] if not previous or refresh else json.loads(
        (folder(pid) / COMPOSE_RECORD).read_text(encoding="utf-8"))
    return {"starts": [{"kind": "service", "id": key, "name": service.get("labels", {}).get("io.gravitee.name") or key}
                       for key, service in config["services"].items()],
            "stops": [], "turns_off": [], "restarts": [], "keeps": [], "independent": True}


def service(pid, service_name, operation):
    value = read(pid)
    if not value or service_name not in value["services"]:
        raise paths.NotFound("No such sandbox service")
    if operation not in ("start", "stop", "restart"):
        raise ValueError("Choose Start, Stop or Restart")
    if operation != "stop" and value.get("clone_pending"):
        raise ValueError(INCOMPLETE_SANDBOX)
    if service_name in value["oneshots"] and operation != "stop":
        raise ValueError("Use Re-seed to run the playground seed")
    def run(job):
        if operation != "stop":
            value["active"] = True
            _write(folder(pid) / RUNTIME_RECORD, value)
        args = ["up", "-d", "--no-deps"] if operation == "start" else [operation]
        job.exec(command(pid, *args, service_name))
    return JOBS.start(f"{operation.capitalize()} {value['services'][service_name]['label']} ({_label(pid)})",
                      [run], key=f"service:{service_key(pid, service_name)}", verb=operation)


def service_group(pid, names, operation, gid, label):
    """Group controls use only captured services of the explicit private sandbox."""
    value = read(pid)
    if not value or not names or any(name not in value["services"] for name in names):
        raise paths.NotFound("No such sandbox services")
    if operation not in ("start", "stop", "restart"):
        raise ValueError("Choose Start, Stop or Restart")
    if operation != "stop" and value.get("clone_pending"):
        raise ValueError(INCOMPLETE_SANDBOX)
    def run(job):
        chosen = [name for name in names if operation == "stop" or name not in value["oneshots"]]
        if operation == "restart":
            rows = containers(pid)
            chosen = [name for name in chosen if rows.get(name, {}).get("State") == "running"]
        if not chosen:
            return
        if operation == "start":
            value["active"] = True
            _write(folder(pid) / RUNTIME_RECORD, value)
        args = ["up", "-d", "--no-deps"] if operation == "start" else [operation]
        job.exec(command(pid, *args, *chosen))
    return JOBS.start(f"{operation.capitalize()} {label} ({_label(pid)})", [run], key=f"group:{gid}", verb=operation)


def service_key(pid, service_name):
    return "runtime-" + hashlib.sha256(pid.encode()).hexdigest()[:16] + "--" + service_name


def resolve_service(key):
    if not isinstance(key, str) or not key.startswith("runtime-"):
        return None
    for file in (paths.ROOT / FOLDER).glob("*/runtime.json"):
        value = json.loads(file.read_text(encoding="utf-8"))
        pid = runtime_settings.alias(value.get("id"))
        if not paths.is_id(pid) or read(pid) != value:
            raise ValueError("A sandbox record is damaged")
        for service_name in value["services"]:
            if service_key(pid, service_name) == key:
                return pid, service_name
    raise paths.NotFound("No such sandbox service")
