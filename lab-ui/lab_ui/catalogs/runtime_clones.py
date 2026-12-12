"""Create stopped child sandboxes without writing to their source or catalog.

Both Shared and private projects copy their complete verified storage while their
writers are briefly paused. The resolved configuration and exact container images
travel with the snapshot; declared offline hooks relocate URLs only in copied storage. Incomplete
targets stay stopped and marked unusable, with their definition retained for cleanup.
"""

import copy
import hashlib
import json
import os
import time
from pathlib import Path

from .. import paths
from ..docker import compose, seed_image, storage
from ..docker.jobs import JOBS, JobFailed
from ..library import runtime_settings
from . import independent, runtime_storage, runtime_urls, standalone

COMPOSE_SERVICE_LABEL = "com.docker.compose.service"
IMAGE_ID_FORMAT = "{{.Id}}"
RUNTIME_RECORD = "runtime.json"


def _configuration(pid):
    if runtime_settings.mode(pid) == "independent":
        value = independent.read(pid)
        if not value or not value.get("initialized") or value.get("clone_pending"):
            raise ValueError("Start this sandbox successfully before cloning it")
        return json.loads((runtime_storage.directory(pid) / "compose.json").read_text(encoding="utf-8"))
    gathered = standalone._gather(pid)
    config = compose.config_json(["-f", paths.CORE_FILE, "-f", paths.ON_FILE], timeout=60)
    own = {key for key, service in gathered["found"]["services"].items()
           if service.get("owner", {}).get("kind") == "playground" and service["owner"].get("id") == pid}
    if not own <= set(config["services"]):
        raise ValueError("Start the source playground successfully before cloning Shared")
    rows = storage.resources(config["name"])
    services = {row["service"] for row in rows["containers"]}
    if services - set(config["services"]):
        raise ValueError("The Shared Lab has containers outside its current configuration")
    required = standalone._keep(config, gathered, standalone._products(gathered))
    lasting = {key for key in required if config["services"][key].get("restart") != "no"
               and config["services"][key].get("labels", {}).get("io.gravitee.role") != "seed"}
    if not lasting <= services:
        raise ValueError("Start the source playground successfully before cloning Shared")
    config["services"] = {key: value for key, value in config["services"].items() if key in services}
    return config


def _running(pid, config):
    rows = storage.resources(config["name"])
    lasting = {key for key, service in config["services"].items()
               if service.get("restart") != "no" and service.get("labels", {}).get("io.gravitee.role") != "seed"}
    live = {row["service"] for row in rows["containers"] if row["state"] == "running"}
    if not lasting or not lasting <= live:
        raise ValueError("Start the source successfully before cloning it")
    if any(row["state"] not in ("running", "exited", "created") for row in rows["containers"]):
        raise ValueError("Wait until the source containers are stable before cloning")
    if runtime_settings.mode(pid) == "independent":
        runtime_storage._owned(pid, rows)
    elif any(row["project"] != config["name"] or not row["directory"]
             or Path(row["directory"]).resolve() != paths.ROOT.resolve() for row in rows["containers"]):
        raise ValueError("A Shared container belongs to another Lab directory")
    return rows


def check(pid):
    config = _configuration(pid)
    _running(pid, config)
    return config


def reason(pid):
    try:
        check(pid)
        return ""
    except (OSError, ValueError, compose.ComposeError) as error:
        return str(error)


def _execute(command, timeout=600):
    rc, out, _ = compose.run(command, timeout=timeout)
    if rc:
        # Configuration, API responses and archived files can contain secrets.
        raise JobFailed("Could not copy the sandbox; its source was preserved")
    return out.strip()


def _helper(job):
    rc, _, _ = compose.run(["docker", "image", "inspect", storage.FILES_IMAGE], timeout=15)
    if rc:
        job.exec(["docker", "pull", storage.FILES_IMAGE])


def _flushes(config, rows):
    commands = {}
    for row in rows:
        if row["state"] != "running":
            continue
        text = config["services"][row["service"]].get("labels", {}).get("io.gravitee.snapshot.flush")
        if text:
            command = json.loads(text)
            if not isinstance(command, list) or not command or not all(isinstance(word, str) and "\0" not in word for word in command) or not command[0]:
                raise ValueError("A snapshot flush command must be a JSON array of arguments")
            commands[row["id"]] = command
    return commands


def _inherit_flushes(config, inspected):
    # Older runtime records predate snapshot metadata. Inherit only a core hook for
    # the exact image already running, without rewriting the source's saved config.
    core = compose.config_json(compose.all_files([]), timeout=30)
    for container in inspected:
        key = container["Config"]["Labels"][COMPOSE_SERVICE_LABEL]
        labels = config["services"][key].setdefault("labels", {})
        candidate = core["services"].get(key, {})
        missing = {label: candidate.get("labels", {}).get(label) for label in ("io.gravitee.snapshot.flush",)
                   if candidate.get("labels", {}).get(label) and not labels.get(label)}
        relocate = core.get("x-gravitee", {}).get("snapshot", {}).get(key, {}).get("relocate")
        captured = config.get("x-gravitee", {}).get("snapshot", {}).get(key, {}).get("relocate")
        if not (missing or relocate is not None and captured is None):
            continue
        rc, image, _ = compose.run(["docker", "image", "inspect", "--format", IMAGE_ID_FORMAT, candidate["image"]], timeout=15)
        if rc or not image.strip() or not (image.strip() == container["Image"] or container.get("Id")
                and compose.same_image(container["Id"], image.strip(), container["Image"])):
            raise ValueError("Apply the source’s settings before cloning: its snapshot metadata and current settings use different images")
        labels.update(missing)
        if relocate is not None and captured is None:
            config.setdefault("x-gravitee", {}).setdefault("snapshot", {}).setdefault(key, {})["relocate"] = relocate


def _paused(ids, action, flush=None):
    paused = []
    flush = flush or {}
    try:
        for cid in ids:
            if cid in flush:
                continue
            _execute(["docker", "pause", cid], timeout=30)
            paused.append(cid)
        # Application writers are paused first. Datastores can then commit their
        # acknowledged in-memory writes before their own processes are frozen.
        for cid in ids:
            if cid in flush:
                _execute(["docker", "exec", cid, *flush[cid]], timeout=120)
                _execute(["docker", "pause", cid], timeout=30)
                paused.append(cid)
        action()
    finally:
        failed = []
        for cid in reversed(paused):
            rc, _, _ = compose.run(["docker", "unpause", cid], timeout=30)
            if rc:
                failed.append(cid)
        if failed:
            raise JobFailed("Could not resume the source containers after copying; unpause " + ", ".join(failed))


def _volume(source, target, key):
    destination = independent.name(target) + "_" + key
    rc, _, _ = compose.run(["docker", "volume", "inspect", destination], timeout=15)
    if not rc:
        raise ValueError("The new sandbox's destination volume already exists; nothing was overwritten")
    _execute(["docker", "volume", "create", "--label", storage.PROJECT + "=" + independent.name(target),
              "--label", "com.docker.compose.volume=" + key, destination], timeout=30)
    _execute(storage.copy_command(source, destination))


def _running_image(container, reference):
    """A locally taggable immutable image containing exactly the container's running platform."""
    running = container["Image"]
    rc, out, _ = compose.run(["docker", "image", "inspect", "--format", IMAGE_ID_FORMAT, running], timeout=15)
    if rc == 0 and out.strip():
        return out.strip()
    # Containerd may report a config digest that image tagging cannot resolve. Compare
    # the running platform manifest against an immutable index, never pin a moving tag.
    rc, out, _ = compose.run(["docker", "image", "inspect", "--format", IMAGE_ID_FORMAT, reference], timeout=15)
    image = out.strip()
    if rc or not image or not container.get("Id") or not compose.same_image(container["Id"], image, running):
        raise ValueError("The source's exact running image is unavailable; update the source before cloning")
    return image


def _pin(target, key, service, image=None):
    image = image or storage.inspect("image", [service["image"]])[0]["Id"]
    tag = independent.name(target) + "/" + key + ":clone"
    _execute(["docker", "image", "tag", image, tag], timeout=30)
    return tag


def _check_canceled(job):
    if job._canceled:
        raise JobFailed("Canceled")


def _files(source, destination):
    if source.is_symlink():
        raise ValueError("A sandbox data folder contains a link")
    if not source.is_dir():
        before = runtime_storage.tree(source)["fingerprint"]
        independent._copy(source, destination)
        if runtime_storage.tree(source)["fingerprint"] != before:
            raise ValueError("The source files changed while copying; retry with a new sandbox")
        return
    before = runtime_storage.tree(source)["fingerprint"]
    # Reject links, pipes and devices before a root helper copies a writable directory.
    for parent, dirs, files in os.walk(source):
        for name in [*dirs, *files]:
            file = Path(parent) / name
            if file.is_symlink() or not (file.is_dir() or file.is_file()):
                raise ValueError("A sandbox data folder contains a link, device, socket or pipe")
    destination.mkdir(parents=True, mode=0o700)
    _execute(storage.copy_command(str(source), str(destination), "bind"))
    if runtime_storage.tree(source)["fingerprint"] != before:
        raise ValueError("The source files changed while copying; retry with a new sandbox")


def _volumes(config, inspected, resources):
    """Include image-declared anonymous volumes, but never adopt an external volume."""
    volumes = {row["name"]: row["key"] for row in resources["volumes"]}
    ids = {row["id"] for row in resources["containers"]}
    if None in volumes.values() or len(set(volumes.values())) != len(volumes):
        raise ValueError("Sandbox volumes have ambiguous storage identities")
    for row in resources["volumes"]:
        users = set(storage.ask("container", "ls", "-a", "-q", "--no-trunc", "--filter", "volume=" + row["name"]).split())
        if row["driver"] != "local" or row["options"] or not users <= ids:
            raise ValueError("A sandbox volume is not exclusive local storage; cloning is held")
        config.setdefault("volumes", {}).setdefault(row["key"], {})
    for container in inspected:
        key = container["Config"]["Labels"][COMPOSE_SERVICE_LABEL]
        for mount in container.get("Mounts", []):
            if mount["Type"] != "volume":
                continue
            _clone_volume_mount(config, volumes, ids, key, mount)
    return volumes


def _clone_volume_mount(config, volumes, ids, key, mount):
    declared = next((entry for entry in config["services"][key].get("volumes", []) if entry["target"] == mount["Destination"]), None)
    if mount["Name"] not in volumes:
        if declared:
            raise ValueError("A declared volume is outside this sandbox's ownership; cloning is held")
        spec = storage.inspect("volume", [mount["Name"]])[0]
        users = set(storage.ask("container", "ls", "-a", "-q", "--no-trunc", "--filter", "volume=" + mount["Name"]).split())
        if spec.get("Driver") != "local" or spec.get("Options") or not users <= ids:
            raise ValueError("An anonymous volume is not exclusive local storage; cloning is held")
        volumes[mount["Name"]] = "clone-" + key + "-" + hashlib.sha256(mount["Destination"].encode()).hexdigest()[:8]
    if declared:
        return
    volume = volumes[mount["Name"]]
    config.setdefault("volumes", {})[volume] = {}
    config["services"][key].setdefault("volumes", []).append({"type": "volume", "source": volume,
        "target": mount["Destination"], "read_only": not mount["RW"]})


def _same_paused_resources(before, after):
    expected, observed = copy.deepcopy(before), copy.deepcopy(after)
    ports = {row["id"]: row["ports"] for row in expected["containers"]}
    for row in expected["containers"]:
        if row["state"] == "running":
            row["state"] = "paused"
    for row in observed["containers"]:
        if row["state"] == "paused" and row["id"] in ports:
            # Engine omits published ports from paused containers' NetworkSettings.
            # Their immutable container identity and verified project must still match.
            row["ports"] = ports[row["id"]]
    return observed == expected


def _published_seeds(config, inspected, repository):
    images = {}
    for row in inspected:
        container = row["Config"]
        key = container["Labels"][COMPOSE_SERVICE_LABEL]
        image = container.get("Image")
        if seed_image.published_reference(repository, image) and seed_image.builds_engine(config["services"].get(key, {})):
            images[key] = image
    return images


def _capture_images(target, config, inspected, published):
    actual = {}
    for row in inspected:
        key = row["Config"]["Labels"][COMPOSE_SERVICE_LABEL]
        actual[key] = _running_image(row, published.get(key) or config["services"][key]["image"])
    for key, service in config["services"].items():
        if key not in actual:
            actual[key] = storage.inspect("image", [service["image"]])[0]["Id"]
        service["image"] = _pin(target, key, service, actual[key])
        service.pop("build", None)
        service["pull_policy"] = "never"
    return actual


def _private_snapshot_config(config, target, original, root, new):
    used = {int(p) for _, value in runtime_storage.known()[0] for p in value.get("ports", {}).values()}
    translate = {str(old): independent._port(used) for old in set(original["ports"].values())}
    ports = {key: translate[str(old)] for key, old in original["ports"].items()}
    config = independent.rewrite(config, translate)
    config["name"] = independent.name(target)
    for service in config["services"].values():
        for port in service.get("ports", []):
            port["published"] = str(translate[str(port["published"])])
        for mount in service.get("volumes", []):
            if mount["type"] != "bind":
                continue
            path = Path(mount["source"])
            if not path.is_relative_to(root):
                raise ValueError("A source sandbox mount escapes its private directory")
            mount["source"] = str(new / path.relative_to(root))
    _replace_config_files(config, root, new)
    return config, ports, translate


def _replace_config_files(config, root, new):
    for kind in ("secrets", "configs"):
        for spec in config.get(kind, {}).values():
            if spec.get("file"):
                spec["file"] = str(new / Path(spec["file"]).relative_to(root))


def _shared_snapshot_config(project, source, target, config):
    gathered = standalone._gather(source)
    nodes = set(gathered["nodes"])
    for key in config["services"]:
        owner = project["services"].get(key, {}).get("owner") or {}
        if owner.get("kind") in gathered["units"] and owner.get("id") in gathered["units"][owner["kind"]]:
            nodes.add((owner["kind"], owner["id"]))
    gathered["nodes"] = sorted(nodes)
    config, ports, binds = independent._config(target, gathered, None, dry_run=True, snapshot=config)
    original = independent._record(target, gathered, config, ports, binds)
    return config, ports, original


def _snapshot_record(original, source, target, config, ports, actual, source_config, published, private, root, new):
    value = copy.deepcopy(original)
    value.update(id=runtime_settings.key(target), project=independent.name(target), label=runtime_settings.instances()[target]["name"],
                 ports=ports, active=False, clone_pending=True, cloned_from=source,
                 prepared_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    if private:
        value["binds"] = {key: str(new / Path(path).relative_to(root)) for key, path in value["binds"].items()}
    value["snapshot"] = _image_record(original, value["services"], source_config, actual, published, private)
    _record_snapshot_services(value["services"], config["services"], published)
    return value


def _image_record(original, services, source_config, actual, published, private):
    details = {"scope": "runtime", "images": actual, "references": {
        key: published.get(key) or (independent.image_reference(original, key, service["image"]) if private else None)
        or service["image"]
        for key, service in source_config["services"].items()}}
    built = {service.get("image") for service in source_config["services"].values() if service.get("build")}
    details["local"] = (original.get("snapshot") or {}).get("local", []) if private and original.get("snapshot") else sorted(
        key for key, service in source_config["services"].items() if key not in published and
        (service.get("build") or service.get("image") in built or service.get("pull_policy") == "never"
         or (services.get(key, {}).get("display") or {}).get("built")))
    return details


def _record_snapshot_services(records, configured, published):
    for key, service in records.items():
        if key in published:
            service["display"]["built"] = False
        service["image"] = configured[key].get("image", "")
        service["ports"] = [str(port["published"]) for port in configured[key].get("ports", [])]
        service["targets"] = {str(port["published"]): str(port["target"]) for port in configured[key].get("ports", [])}


def _snapshot_files(private, root, new, binds, config, source_config):
    if private:
        files = [(root / name, new / name) for name in ("inputs", "mounts") if (root / name).exists()]
    else:
        files = [(Path(real), Path(destination)) for real, destination in binds.items()]
        for kind in ("configs", "secrets"):
            for key, spec in config.get(kind, {}).items():
                if spec.get("file"):
                    files.append((Path(source_config[kind][key]["file"]).resolve(), Path(spec["file"])))
    return files


def _copy_snapshot_files(files):
    for origin, destination in files:
        if any(parent != origin and parent in origin.parents and destination == copy / origin.relative_to(parent)
               for parent, copy in files):
            continue   # Overlapping mounts must remain views of the same copied directory.
        if origin.exists():
            _files(origin, destination)
        else:
            destination.mkdir(parents=True, mode=0o700)


def _snapshot(job, project, source, target, config):
    source_config = copy.deepcopy(config)
    private = runtime_settings.mode(source) == "independent"
    original = independent.read(source) if private else None
    root = runtime_storage.directory(source) if private else paths.ROOT
    new = independent.folder(target)
    rows = _running(source, config)
    new.mkdir(parents=True, mode=0o700, exist_ok=True)
    # Freeze the running images, even when the source's mutable local tag changes later.
    inspected = storage.inspect("container", [row["id"] for row in rows["containers"]])
    files = independent.command(source)[len(compose.COMPOSE):] if private else ["-f", paths.CORE_FILE, "-f", paths.ON_FILE]
    # The published seed starts with a temporary override. Its container records the reference that was used.
    published = _published_seeds(config, inspected, project.get("published_seeder"))
    hashes = compose.config_hashes(seed_image.override(files, published))
    if hashes is None or any(hashes.get(row["Config"]["Labels"][COMPOSE_SERVICE_LABEL])
                             != row["Config"]["Labels"].get("com.docker.compose.config-hash") for row in inspected):
        raise ValueError("The source configuration differs from its containers; apply its settings before cloning")
    _inherit_flushes(config, inspected)
    volumes = _volumes(config, inspected, rows)
    flushes = _flushes(config, rows["containers"])
    writable = [mount["source"] for service in config["services"].values() for mount in service.get("volumes", [])
                if mount["type"] == "bind" and not mount.get("read_only")]
    if storage.bind_writers(writable) - {row["id"] for row in rows["containers"]}:
        raise ValueError("A sandbox file is writable by another container; its clone cannot be isolated safely")
    actual = _capture_images(target, config, inspected, published)
    if private:
        config, ports, translate = _private_snapshot_config(config, target, original, root, new)
    else:
        config, ports, original = _shared_snapshot_config(project, source, target, config)
        translate = ports
    value = _snapshot_record(original, source, target, config, ports, actual, source_config, published, private, root, new)
    independent._write(new / RUNTIME_RECORD, value)
    independent._write(new / "compose.json", config)

    def transfer():
        _check_snapshot_source(job, source, source_config, rows, private)
        files = _snapshot_files(private, root, new, value["binds"], config, source_config)
        _copy_snapshot_files(files)
        for volume, key in volumes.items():
            _check_canceled(job)
            _volume(volume, target, key)

    job.step("Copy sandbox storage; briefly pause its writers")
    _paused([row["id"] for row in rows["containers"] if row["state"] == "running"], transfer, flushes)
    independent._rewrite_input_urls(new, translate)
    _check_canceled(job)
    job.step("Update local URLs in the clone's copied data")
    runtime_urls.relocate(config, target, runtime_urls.ports(source_config, config, inspected, {**ports, **translate}), _execute)
    return value


def _check_snapshot_source(job, source, source_config, rows, private):
    _check_canceled(job)
    # No queued operation or changed ownership can widen the copy after the preview.
    again = storage.resources(source_config["name"])
    if private:
        runtime_storage._owned(source, again)
    if not _same_paused_resources(rows, again):
        raise ValueError("The source changed while preparing its clone")
    if _configuration(source) != source_config:
        raise ValueError("The source configuration changed while preparing its clone")


def create(project, source, target):
    config = check(source)

    def run(job):
        # Record the guard before copying even the first input. A failed compiler
        # must leave a deletable, unusable clone instead of an ordinary fresh child.
        independent._write(independent.folder(target) / RUNTIME_RECORD, {
            "schema": 1, "id": runtime_settings.key(target), "playground": runtime_settings.source(target),
            "project": independent.name(target), "clone_pending": True, "cloned_from": source,
            "initialized": False, "active": False, "ports": {}, "binds": {}, "services": {}, "oneshots": [],
            "catalogs": [], "units": [], "plugins": {}, "tested": {"versions": {}, "services": {}}})
        _helper(job)
        _check_canceled(job)
        check(source)
        # The destination never starts during a snapshot, including after failures.
        value = _snapshot(job, project, source, target, config)
        _check_canceled(job)
        value.update(clone_pending=False, initialized=True, active=False)
        independent._write(independent.folder(target) / RUNTIME_RECORD, value)
        job.lines.append("Created a stopped sandbox clone; its source and other playgrounds were preserved")
    return JOBS.start("Clone sandbox", [run], key=f"playground:{target}", verb="create")
