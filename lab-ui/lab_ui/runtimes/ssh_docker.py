"""Copy a deployment's read-only files to its Docker host and forward its console ports."""

import atexit
from base64 import b64encode
import hashlib
import io
from pathlib import Path, PurePosixPath
import re
import shlex
import socket
import subprocess
import tarfile
from threading import Lock
import time
from urllib.parse import urlsplit

from .model import command

MAX_INPUTS = 16 * 1024 * 1024
DEPLOYMENT = re.compile(r"gravitee-rt-[a-f0-9]{16}")
TUNNELS = {}
LOCK = Lock()


def ssh_args(endpoint):
    uri = urlsplit(endpoint)
    host = uri.hostname
    if (uri.scheme != "ssh" or not host or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.:-]*", host)
            or host.casefold() in ("localhost", "localhost.localdomain")
            or uri.password is not None or uri.path not in ("", "/") or uri.query or uri.fragment):
        raise ValueError("Choose an SSH Docker context for a remote host using its default Docker socket")
    try:
        if socket.inet_pton(socket.AF_INET, host)[0] in (0, 127):
            raise ValueError("Choose a remote Docker host")
    except OSError:
        if host in ("::", "::1"):
            raise ValueError("Choose a remote Docker host")
    user = uri.username
    if user and not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*", user):
        raise ValueError("Choose an SSH Docker context with a valid user")
    return ["ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o", "ConnectTimeout=8",
            "-o", "PermitLocalCommand=no", *(["-l", user] if user else []), *(["-p", str(uri.port)] if uri.port else []),
            "--", host]


def run(endpoint, script, *args, data=None):
    shell = shlex.join(["sh", "-c", script, "sh", *args])
    return command(["ssh", "-o", "ClearAllForwardings=yes", *ssh_args(endpoint)[1:], shell], data=data, timeout=40).strip()


def directory(endpoint, deployment):
    if not DEPLOYMENT.fullmatch(deployment):
        raise ValueError("Invalid runtime deployment ID")
    home = run(endpoint, 'printf "%s\\n" "$HOME"')
    path = PurePosixPath(home)
    if not path.is_absolute() or ".." in path.parts or not all(c.isprintable() for c in home) or not home.strip("/"):
        raise ValueError("The remote host did not supply a usable home directory")
    return str(path / ".gravitee-lab-runtime" / deployment)


def files_for(folder, sources, digests):
    """Package only validated files, with names controlled by the deployment."""
    archive = io.BytesIO()
    remaining = MAX_INPUTS
    with tarfile.open(fileobj=archive, mode="w", format=tarfile.USTAR_FORMAT) as tar:
        for path, name in sources.items():
            relative = Path(path).relative_to(folder)
            if any(part.startswith(".") or part.casefold() in ("secrets", "credentials") for part in relative.parts):
                raise ValueError("Remote Docker cannot copy private settings or credentials")
            file = folder / relative
            if not file.is_file() or file.resolve() != file:
                raise ValueError("Choose regular input files inside the playground")
            with file.open("rb") as handle:
                body = handle.read(remaining + 1)
            remaining -= len(body)
            if remaining < 0:
                raise ValueError("Remote Docker input files exceed 16 MB")
            if hashlib.sha256(body).hexdigest() != digests[path]:
                raise ValueError("A mounted file changed. Remove this deployment and start again.")
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(body), 0o644
            tar.addfile(info, io.BytesIO(body))
    return archive.getvalue()


# The deployment directory and file names come from the Lab. Never follow a replacement directory or
# extract over a previous staging directory. A retry can reuse a complete, immutable copy.
STAGE = """
set -eu
umask 077
dest=$1
parent=${dest%/*}
test ! -L "$parent"
mkdir -p "$parent"
test ! -L "$dest"
test ! -L "$dest/.ready"
if test -f "$dest/.ready"; then
    cat >/dev/null
    exit 0
fi
temp=$(mktemp -d "$parent/.stage.XXXXXXXX")
trap 'rm -f "$temp"/input-* "$temp/.ready" "$temp/archive.tar"; rmdir "$temp"' EXIT
base64 -d > "$temp/archive.tar"
tar -xf "$temp/archive.tar" -C "$temp"
chmod 644 "$temp"/input-*
rm "$temp/archive.tar"
touch "$temp/.ready"
if test -e "$dest"; then exit 1; fi
mv "$temp" "$dest"
trap - EXIT
"""


def stage(endpoint, dest, contents):
    if contents:
        run(endpoint, STAGE, dest, data=b64encode(contents).decode("ascii"))


def clear(endpoint, dest, names):
    if names:
        run(endpoint, '''set -eu
dest=$1
shift
test ! -L "${dest%/*}"
test ! -L "$dest"
if test -d "$dest"; then
  for file do rm -f "$dest/$file"; done
  rm -f "$dest/.ready"
  rmdir "$dest"
fi''', dest, *names)


def _close(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


@atexit.register
def close_tunnels(deployment=None):
    with LOCK:
        for key, (process, _) in list(TUNNELS.items()):
            if deployment is None or deployment == key[0]:
                _close(process)
                TUNNELS.pop(key)


def tunnel(endpoint, deployment, remote):
    with LOCK:
        key = deployment, remote
        prior = TUNNELS.get(key)
        if prior and prior[0].poll() is None:
            return prior[1]
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        args = ssh_args(endpoint)
        args[-2:-2] = ["-N", "-o", "ExitOnForwardFailure=yes", "-o", "ControlMaster=no", "-o", "ControlPath=none",
                        "-L", f"127.0.0.1:{port}:127.0.0.1:{remote}"]
        process = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            end = time.monotonic() + 10
            while process.poll() is None and time.monotonic() < end:
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                        TUNNELS[key] = process, port
                        return port
                except OSError:
                    time.sleep(.1)
            raise RuntimeError("Could not open the SSH tunnel to this playground")
        finally:
            if TUNNELS.get(key) != (process, port):
                _close(process)
