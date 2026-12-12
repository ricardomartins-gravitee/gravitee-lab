"""Named sandbox identities beneath playgrounds; ordinary playgrounds always use Shared.

The registry is machine-local. Legacy private projects keep their Docker identities
and folders when exposed as named children; creating another instance never reassigns data.
"""

import hashlib
import json
import re
import threading
import uuid
from pathlib import Path

from .. import paths

FILE = ".lab/playground-runtimes.json"
LOCK = threading.RLock()
PROJECT = re.compile(r"gravitee-pg-[0-9a-f]{20}")


def read():
    file = paths.ROOT / FILE
    if not file.exists():
        return {"schema": 1, "default": "shared", "playgrounds": {}, "instances": {}}
    try:
        value = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ValueError("Playground sandbox registry cannot be read") from error
    if (not isinstance(value, dict) or type(value.get("schema")) is not int or value.get("schema") != 1
            or value.get("default") not in ("shared", "independent") or not isinstance(value.get("playgrounds"), dict)
            or any(not paths.is_id(pid) or mode not in ("shared", "independent") for pid, mode in value["playgrounds"].items())
            or not isinstance(value.get("instances", {}), dict)):
        raise ValueError("Playground sandbox registry is damaged")
    _check_identities(value.get("instances", {}))
    return value


def _check_identities(rows):
    identities, names, projects = set(), set(), set()
    for rid, row in rows.items():
        if (not paths.is_id(rid) or not isinstance(row, dict) or not paths.is_id(row.get("playground"))
                or not isinstance(row.get("name"), str) or not row["name"].strip() or len(row["name"]) > 60
                or not paths.is_id(row.get("storage", rid))):
            raise ValueError("A named sandbox identity is damaged")
        identity, named = row.get("storage", rid), (row["playground"], row["name"].casefold())
        project = row.get("project")
        if project is not None:
            if not isinstance(project, str) or not PROJECT.fullmatch(project) or project in projects:
                raise ValueError("Named sandbox Docker projects are ambiguous")
            projects.add(project)
        if identity in identities or named in names or identity == row["playground"] and "storage" not in row:
            raise ValueError("Named sandbox identities are ambiguous")
        identities.add(identity)
        names.add(named)


def _write(value):
    file = paths.ROOT / FILE
    file.parent.mkdir(parents=True, exist_ok=True)
    paths.write_atomic(file, json.dumps(value, indent=2) + "\n", mode=0o600)


def instances():
    return read().get("instances", {})


def key(rid):
    return instances().get(rid, {}).get("storage", rid)


def source(rid):
    return instances().get(rid, {}).get("playground", rid)


def alias(identity):
    return next((rid for rid, row in instances().items() if row.get("storage", rid) == identity), identity)


def mode(pid):
    return "independent" if pid in instances() else "shared"


def legacy_project(identity, root):
    digest = hashlib.sha256((str(root) + "\0" + identity).encode()).hexdigest()[:20]
    return "gravitee-pg-" + digest


def _legacy_root(root):
    """Recognize the sandbox namespace preserved by an earlier manual move."""
    marker = root / ".lab/sandbox-location.json"
    if not marker.is_file():
        return root
    value = json.loads(marker.read_text(encoding="utf-8"))
    origin = Path(value["origin"])
    if value.get("current") != str(root) or not origin.is_absolute() or (origin.exists() and origin.resolve() != root):
        raise ValueError("The sandbox relocation does not match this Lab")
    return origin


def initialize(ids):
    """Expose legacy private data as a child without moving files, volumes, containers or ports."""
    with LOCK:
        value = read()
        before = json.dumps(value, sort_keys=True)
        rows = value.setdefault("instances", {})
        stored = {row.get("storage", rid): rid for rid, row in rows.items()}
        root = paths.ROOT.resolve()
        for old in _runtimes():
            identity = old.get("id")
            if not paths.is_id(identity):
                continue
            if identity not in stored:
                rid = "runtime-" + uuid.uuid4().hex
                pid = old.get("playground", identity)
                label, index = "Independent", 1
                names = {row["name"].casefold() for row in rows.values() if row["playground"] == pid}
                while label.casefold() in names:
                    index += 1
                    label = "Independent " + str(index)
                rows[rid] = {"playground": pid, "name": label, "storage": identity}
                stored[identity] = rid
            row = rows[stored[identity]]
            project = old.get("project")
            if "project" in row or not project:
                continue
            if project in (legacy_project(identity, root), legacy_project(identity, _legacy_root(root))):
                row["project"] = project
        value["default"] = "shared"
        value["playgrounds"] = dict.fromkeys(ids, "shared")
        if json.dumps(value, sort_keys=True) != before or not (paths.ROOT / FILE).exists():
            _write(value)


def create(pid, name):
    if not paths.is_id(pid):
        raise paths.NotFound("No such playground")
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 60 or any(ord(c) < 32 for c in name):
        raise ValueError("Give the sandbox a name of 1 to 60 characters")
    name = name.strip()
    if name.casefold() == "shared":
        raise ValueError("Shared names the shared platform; choose another name")
    with LOCK:
        value = read()
        rows = value.setdefault("instances", {})
        if any(row["playground"] == pid and row["name"].casefold() == name.casefold() for row in rows.values()):
            raise ValueError("This playground already has a sandbox with that name")
        token = uuid.uuid4().hex
        rid = "runtime-" + token
        rows[rid] = {"playground": pid, "name": name, "project": "gravitee-pg-" + token[:20]}
        _write(value)
        return {"id": rid, **rows[rid]}


def forget(rid):
    with LOCK:
        value = read()
        if rid not in value.get("instances", {}):
            raise paths.NotFound("No such sandbox")
        del value["instances"][rid]
        _write(value)


def _runtimes():
    found = []
    for file in (paths.ROOT / ".lab/runtimes").glob("*/runtime.json"):
        try:
            value = json.loads(file.read_text(encoding="utf-8"))
            if (not isinstance(value, dict) or type(value.get("active")) is not bool
                    or not isinstance(value.get("catalogs"), list)
                    or any(not isinstance(ns, str) for ns in value["catalogs"])):
                raise ValueError("Invalid sandbox record")
            found.append(value)
        except (OSError, ValueError) as error:
            raise ValueError("A sandbox record cannot be read; catalog changes are held") from error
    return found


def active_catalogs():
    return {ns for value in _runtimes() if value["active"] for ns in value["catalogs"]}


def active_projects():
    return {value["project"] for value in _runtimes() if value["active"] and isinstance(value.get("project"), str)}


def holds(kind, uid):
    return any(value["active"] and [kind, uid] in value.get("units", []) for value in _runtimes())
