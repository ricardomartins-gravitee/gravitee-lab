"""Named connections for runtime providers, separate from playgrounds and deployments."""

import json
from pathlib import Path
from threading import Lock
from uuid import uuid4

from ..paths import LAB_DIR, ROOT, NotFound, utc, write_record
from .docker import remote_contexts
from .model import Target, name
from .providers import PROVIDERS

FILE = f"{LAB_DIR}/runtime-targets.json"
LOCK = Lock()


def _read():
    try:
        rows = json.loads((ROOT / FILE).read_text(encoding="utf-8"))
        if not isinstance(rows, dict):
            raise ValueError("Expected a target registry")
        return rows
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as error:
        # Don't replace a damaged registry with an empty one when adding a target.
        raise RuntimeError("Couldn't read saved runtime targets") from error


def _display(row):
    view = {key: row[key] for key in ("id", "name", "provider", "context", "namespace", "check")}
    if row.get("remote") is True:
        view["remote"] = True
    return view


def listing():
    return {
        "providers": [{"id": key, "name": provider.label} for key, provider in PROVIDERS.items()],
        "targets": sorted((_display(row) for row in _read().values()), key=lambda row: row["name"].casefold()),
    }


def _field(body, key, label, limit):
    value = body.get(key, "")
    if not isinstance(value, str) or any(not c.isprintable() for c in value) or len(value) > limit:
        raise ValueError(f"Enter a valid {label}")
    value = value.strip()
    if not value:
        raise ValueError(f"Enter a {label}")
    return value


def _target(body):
    provider = body.get("provider")
    if not isinstance(provider, str) or provider not in PROVIDERS:
        raise ValueError("Choose a runtime provider")
    context = _field(body, "context", "context", 256)
    if context.startswith("-"):
        raise ValueError("Enter a valid context")
    if provider == "docker":
        return Target(provider, context, remote=body.get("remote") is True)
    path = Path(_field(body, "kubeconfig", "kubeconfig path", 4096)).expanduser()
    if not path.is_absolute():
        raise ValueError("Enter an absolute kubeconfig path")
    namespace = _field(body, "namespace", "namespace", 63)
    try:
        name(namespace)
    except ValueError as error:
        raise ValueError("Enter a namespace with lowercase letters, digits and dashes") from error
    return Target(provider, context, str(path), namespace)


def add(body):
    label = _field(body, "name", "target name", 80)
    target = _target(body)
    if target.remote and target.context not in remote_contexts():
        raise ValueError("Choose an existing SSH Docker context")
    with LOCK:
        rows = _read()
        if any(row["name"].casefold() == label.casefold() for row in rows.values()):
            raise ValueError("A runtime target already has that name")
        key = uuid4().hex
        rows[key] = row = {"id": key, "name": label, "provider": target.provider, "context": target.context,
                           "kubeconfig": target.kubeconfig, "namespace": target.namespace, "check": None}
        if target.remote:
            row["remote"] = True
        write_record(ROOT / FILE, rows, mode=0o600)
    return _display(row)


def get(key):
    rows = _read()
    if not isinstance(key, str) or key not in rows:
        raise NotFound("No such runtime target")
    return _target(rows[key])


def test_connection(key):
    target = get(key)
    provider = PROVIDERS[target.provider]
    try:
        provider.check_connection(target)
        result = {"ok": True}
    except (ValueError, RuntimeError) as error:
        result = {"ok": False, "reason": str(error)}
    except OSError:
        result = {"ok": False, "reason": "Couldn't read the target's local configuration"}
    result["at"] = utc()
    with LOCK:
        rows = _read()
        rows[key]["check"] = result
        write_record(ROOT / FILE, rows, mode=0o600)
    return result
