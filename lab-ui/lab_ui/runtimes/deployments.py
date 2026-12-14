"""Read and serialize deployment plans shared by the runtime command and the Lab UI."""

from contextlib import contextmanager
from dataclasses import asdict
import fcntl
import hashlib
import json
import re

from ..paths import LAB_DIR, ROOT, write_atomic
from .model import Plan, Target

STATE = ROOT / LAB_DIR / "deployments"
ID = re.compile(r"gravitee-rt-[a-f0-9]{16}")


def record(folder, key):
    if not isinstance(key, str) or not ID.fullmatch(key):
        raise ValueError("Choose a runtime deployment ID")
    return folder / (key + ".json")


def read(folder, key):
    file = record(folder, key)
    if not file.is_file() or file.is_symlink():
        raise ValueError("There is no saved plan for this deployment")
    data = json.loads(file.read_text(encoding="utf-8"))
    data["target"] = Target(**data["target"])
    plan = Plan(**data)
    if plan.id != key:
        raise ValueError("The deployment does not match its record")
    return plan


def save(folder, plan):
    write_atomic(record(folder, plan.id), json.dumps(asdict(plan), ensure_ascii=True), mode=0o600)


@contextmanager
def lock(folder):
    if folder.is_symlink():
        raise ValueError("The runtime record folder cannot be a link")
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (folder / ".lock").open("a") as file:
        fcntl.flock(file, fcntl.LOCK_EX)
        yield


def fingerprint(plan, resources):
    return hashlib.sha256(json.dumps([plan.id, plan.identity, resources], sort_keys=True).encode()).hexdigest()
