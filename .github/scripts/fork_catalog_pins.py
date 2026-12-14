"""Promote a published fork release to one catalog and confirm its PR CI was queued."""

import base64
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

LAB = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(LAB / "lab-ui"))
from lab_ui.catalogs import gitx, standard  # noqa: E402
from lab_ui.catalogs.tree import FolderTree  # noqa: E402

MAIN = "refs/remotes/origin/main"
BRANCH_PREFIX = "lab/pin-"
TAG = standard.RELEASE_TAG.pattern
COMMIT = re.compile(r"[a-f0-9]{40}")
REPOSITORY = re.compile(r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+")
NOTE = re.compile(r"<!-- fork-release-pin -->.*?<!-- /fork-release-pin -->\s*", re.S)


def git(folder, *args, allowed=(0,), raw=False):
    network = args[0] == "clone"
    auth = ["-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential"] if network else []
    env = {"GH_TOKEN": os.environ["GH_TOKEN"]} if network else None
    result = gitx.run([*auth, *args], cwd=str(folder) if folder is not None else None, env=env, timeout=120)
    if result.code not in allowed:
        raise ValueError(f"git {args[0]} failed: {gitx.redact(result.err).strip()}")
    return result.code, result.out if raw else result.out.decode("utf-8").strip()


def api(path, *, method="GET", payload=None, paginate=False):
    command = ["gh", "api", "--method", method, path]
    if paginate:
        command.extend(["--paginate", "--slurp"])
    if payload is not None:
        command.extend(["--input", "-"])
    result = subprocess.run(command, capture_output=True, text=True, timeout=45,
                            input=json.dumps(payload) if payload is not None else None)
    if result.returncode:
        raise ValueError(result.stderr.strip() or "GitHub did not complete the request")
    data = json.loads(result.stdout)
    return [item for page in data for item in page] if paginate else data


def open_pin(pulls, repository):
    owned = [pull for pull in pulls if (pull["head"].get("repo") or {}).get("full_name") == repository
             and re.fullmatch(BRANCH_PREFIX + TAG, pull["head"]["ref"])]
    if len(owned) > 1:
        raise ValueError("Multiple pin pull requests are open. Keep one before retrying.")
    return owned[0] if owned else None


def newer_pin(folder, fork, commit):
    held = (standard.declared(FolderTree(folder)).data or {}).get("lab")
    old = held.get("ref") if isinstance(held, dict) else None
    if not isinstance(old, str) or not COMMIT.fullmatch(old) or held.get("repository") != fork:
        raise ValueError("The catalog does not have a valid pin for this Lab fork.")
    return old != commit and git(LAB, "merge-base", "--is-ancestor", commit, old, allowed=(0, 1))[0] == 0


def index_delta(folder, base):
    _, output = git(folder, "diff", "--cached", "--raw", "--no-abbrev", "--no-renames", "-z", base)
    records = output.split("\0")
    changes = {}
    for header, path in zip(records[::2], records[1::2]):
        old_mode, mode, _, oid, _ = header.removeprefix(":").split()
        changes[path] = (old_mode, None) if mode == "000000" else (mode, oid)
    return changes


def signed_commit(folder, repository, parents, tree, message):
    """Create the commit with the installation token and let GitHub supply its identity and signature."""
    path = f"repos/{repository}/git"
    base_tree = git(folder, "rev-parse", f"{parents[0]}^{{tree}}")[1]
    if tree != base_tree:
        # A blob that matches the other parent is already in GitHub's repository.
        other_changes = index_delta(folder, parents[1]) if len(parents) == 2 else None
        entries = []
        for name, (mode, oid) in index_delta(folder, parents[0]).items():
            kind = "commit" if mode == "160000" else "blob"
            if oid and kind == "blob" and (other_changes is None or name in other_changes):
                content = git(folder, "cat-file", "blob", oid, raw=True)[1]
                blob = api(f"{path}/blobs", method="POST",
                           payload={"content": base64.b64encode(content).decode("ascii"), "encoding": "base64"})
                if blob["sha"] != oid:
                    raise ValueError(f"GitHub returned a different blob for {name}.")
            entries.append({"path": name, "mode": mode, "type": kind, "sha": oid})
        stored = api(f"{path}/trees", method="POST", payload={"base_tree": base_tree, "tree": entries})
        if stored["sha"] != tree:
            raise ValueError("GitHub returned a tree that differs from the prepared catalog.")
    created = api(f"{path}/commits", method="POST", payload={"message": message, "tree": tree, "parents": parents})
    return verified_head(created)


def verified_head(commit):
    head = commit["sha"]
    if (commit.get("verification") or {}).get("verified") is not True:
        raise ValueError(f"GitHub did not verify the signature for {head[:7]}.")
    return head


def update_pin_ref(repository, branch, existing, head):
    path = f"repos/{repository}/git"
    if not existing:
        api(f"{path}/refs", method="POST", payload={"ref": f"refs/heads/{branch}", "sha": head})
        return
    if api(f"{path}/ref/heads/{branch}")["object"]["sha"] != existing:
        raise ValueError("The pin branch moved during the update. Retry the catalog job.")
    api(f"{path}/refs/heads/{branch}", method="PATCH", payload={"sha": head, "force": False})


def prepare(folder, repository, base_ref, branch, previous, fork, commit, tag):
    if newer_pin(folder, fork, commit):
        return None
    tracking = f"refs/remotes/origin/{branch}"
    _, existing = git(folder, "rev-parse", "--verify", "--quiet", tracking, allowed=(0, 1))
    if previous and existing != previous["head"]["sha"]:
        raise ValueError("The pin branch moved during the update. Retry the catalog job.")
    base = git(folder, "rev-parse", base_ref)[1]
    parents = [base]
    if existing:
        git(folder, "switch", "--detach", existing)
        if newer_pin(folder, fork, commit):
            return None
        if git(folder, "merge-base", "--is-ancestor", existing, base, allowed=(0, 1))[0] == 0:
            git(folder, "switch", "--detach", base)
        else:
            parents = [existing]
            if git(folder, "merge-base", "--is-ancestor", base, existing, allowed=(0, 1))[0] == 1:
                code, merged = git(folder, "merge-tree", "--write-tree", "--name-only", "--no-messages",
                                   existing, base, allowed=(0, 1))
                if code:
                    raise ValueError("The pin branch conflicts with main. Resolve the conflicts and retry the catalog job.")
                git(folder, "read-tree", "--reset", "-u", merged)
                parents.append(base)

    before = git(folder, "write-tree")[1]
    plan = standard.upgrade_plan(FolderTree(folder), {"lab_ref": commit, "lab": LAB})
    changed = standard.upgrade_apply(folder, plan)
    if changed:
        git(folder, "add", "--", *changed)
        git(folder, "diff", "--cached", "--check", before)
    tree = git(folder, "write-tree")[1]
    if not previous and tree == git(folder, "rev-parse", f"{base}^{{tree}}")[1]:
        return None
    if len(parents) == 2 or tree != before:
        head = signed_commit(folder, repository, parents, tree, f"Pin Gravitee Lab to {tag}")
    else:
        head = parents[0]
        if not previous:
            verified_head(api(f"repos/{repository}/git/commits/{head}"))
    if head != existing:
        update_pin_ref(repository, branch, existing, head)
    return head


def pull_request(repository, branch, previous, fork, tag, commit):
    title = f"Pin the catalog to Lab {tag}"
    release = f"https://github.com/{fork}/releases/tag/{tag}"
    note = (f"<!-- fork-release-pin -->\nPin the catalog to [Lab {tag}]({release}) at `{commit}` "
            "and regenerate its managed catalog files.\n<!-- /fork-release-pin -->")
    path = f"repos/{repository}/pulls"
    if previous is None:
        return api(path, method="POST", payload={"head": branch, "base": "main", "title": title, "body": note})
    prior_body = previous.get("body") or ""
    rest = NOTE.sub("", prior_body).strip()
    body = f"{note}\n\n{rest}" if rest else note
    if prior_body != body or previous["title"] != title:
        return api(f"{path}/{previous['number']}", method="PATCH", payload={"title": title, "body": body})
    return previous


def ci_run(repository, branch, head, timeout=450):
    deadline = time.monotonic() + timeout
    while True:
        result = api(f"repos/{repository}/actions/workflows/ci.yml/runs?event=pull_request&head_sha={head}")
        for run in result["workflow_runs"]:
            if run["head_branch"] == branch and run["head_sha"] == head:
                return run["html_url"]
        if time.monotonic() >= deadline:
            raise ValueError(f"GitHub did not queue catalog CI for {head[:7]}. Check the PR's Actions status.")
        time.sleep(15)


def report(message):
    print(message)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as output:
            output.write(f"{message}\n")


def promote(fork, repository, tag, commit):
    if not (REPOSITORY.fullmatch(fork) and REPOSITORY.fullmatch(repository) and ".." not in fork + repository
            and fork.split("/")[0] == repository.split("/")[0] and re.fullmatch(TAG, tag)
            and COMMIT.fullmatch(commit)):
        raise ValueError("The fork, catalog or release is invalid.")
    for ref in ("HEAD", f"refs/tags/{tag}^{{commit}}"):
        if git(LAB, "rev-parse", "--verify", ref)[1] != commit:
            raise ValueError(f"The checkout and tag {tag} must both point to the published commit.")

    path = f"repos/{repository}/pulls"
    previous = open_pin(api(f"{path}?state=open&base=main&per_page=100", paginate=True), repository)
    branch = previous["head"]["ref"] if previous else BRANCH_PREFIX + tag
    if previous is None:
        earlier = api(f"{path}?state=closed&head={repository.split('/')[0]}:{branch}&per_page=100")
        if earlier:
            report(f"{repository} already closed its pin PR for {tag}.")
            return

    with tempfile.TemporaryDirectory(prefix="gravitee-catalog-pin-") as scratch:
        folder = Path(scratch) / "catalog"
        git(None, "clone", "--no-tags", "--branch", "main", "--config", "core.symlinks=false",
            "-c", "transfer.fsckObjects=true", "--", f"https://github.com/{repository}.git", str(folder))
        head = prepare(folder, repository, MAIN, branch, previous, fork, commit, tag)
    if head is None:
        report(f"{repository} already pins {tag} or a newer release.")
        return
    pull = pull_request(repository, branch, previous, fork, tag, commit)
    report(f"[{repository} PR #{pull['number']}]({pull['html_url']}) pins {tag}.")
    report(f"[Catalog CI]({ci_run(repository, branch, head)}) for `{head[:7]}`.")


if __name__ == "__main__":
    try:
        promote(*(os.environ[name] for name in (
            "GITHUB_REPOSITORY", "CATALOG_REPOSITORY", "LAB_RELEASE_TAG", "LAB_RELEASE_COMMIT")))
    except (KeyError, OSError, ValueError, subprocess.SubprocessError, gitx.CatalogError,
            gitx.OutputLimit, standard.UpgradeError) as error:
        message = str(error)
        token = os.environ.get("GH_TOKEN")
        sys.exit(f"Catalog pin update: {message.replace(token, '[redacted]') if token else message}")
