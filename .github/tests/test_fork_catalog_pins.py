"""Exercise release promotion against temporary Git repos and a fake GitHub API."""

import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import fork_catalog_pins as pins  # noqa: E402

FORK = "owner/lab"
CATALOG = "owner/catalog"


@unittest.skipUnless(shutil.which("git"), "git is not installed")
class CatalogPinTest(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory(prefix="fork-catalog-pins-")
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.lab = self.root / "lab"
        self.catalog = self.root / "catalog"
        self.remote = self.root / "remote.git"
        self.env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
        self.patch(pins, "LAB", self.lab)
        self.patch(pins, "git", self.git)
        self.patch(pins, "api", self.api)
        self.patch(pins, "report", mock.Mock())
        self.pr = None
        self.posts = 0
        self.can_sign = True
        self.signed_commits = {}
        self.initial_guide = "First line\n" + "Middle line\n" * 8 + "Last line\n"
        for folder in (self.lab, self.catalog):
            folder.mkdir()
            self.git(folder, "init", "-q", "-b", "main")
            self.git(folder, "config", "user.name", "Test")
            self.git(folder, "config", "user.email", "test@example.invalid")
        manifest = pins.standard.MANIFEST_IN_LAB
        self.write(self.lab, manifest, json.dumps({"level": pins.standard.LEVEL}))
        self.git(self.lab, "add", manifest)
        self.old = self.release("v1.0.0")
        self.first = self.release("v1.0.0-rev.1")
        self.write(self.catalog, "catalog.yml", "x-gravitee-catalog:\n  id: sample\n  name: Sample\n")
        self.write(self.catalog, ".github/standard.json", json.dumps({
            "lab": {"repository": FORK, "ref": self.old}, "standard": pins.standard.LEVEL,
            "form": "inline", "platforms": ["linux/amd64"],
        }))
        self.write(self.catalog, "guide.md", self.initial_guide)
        self.write(self.catalog, "obsolete.md", "Remove this from main later.\n")
        self.git(self.catalog, "add", ".")
        self.git(self.catalog, "commit", "-m", "Create a catalog")
        self.git(None, "clone", "--bare", str(self.catalog), str(self.remote))
        self.git(self.catalog, "remote", "add", "origin", str(self.remote))

    def patch(self, module, name, value):
        patcher = mock.patch.object(module, name, value)
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def write(folder, path, content):
        file = folder / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(content, encoding="utf-8")

    def git(self, folder, *args, allowed=(0,), raw=False, data=None, env=None):
        if args[0] == "clone" and args[-2] == f"https://github.com/{CATALOG}.git":
            args = (*args[:-2], str(self.remote), args[-1])
        result = subprocess.run(["git", *args], cwd=folder or self.root, capture_output=True, text=not raw,
                                input=data, env={**self.env, **(env or {})})
        if result.returncode not in allowed:
            raise ValueError(result.stderr)
        return result.returncode, result.stdout if raw else result.stdout.strip()

    def release(self, tag):
        self.git(self.lab, "commit", "--allow-empty", "-m", tag)
        self.git(self.lab, "tag", tag)
        self.git(self.lab, "update-ref", pins.MAIN, "HEAD")
        return self.git(self.lab, "rev-parse", "HEAD")[1]

    def git_api(self, path, method, payload):
        def git(*args, **options):
            return self.git(self.remote, *args, **options)

        if path == "blobs" and method == "POST":
            self.assertEqual(payload["encoding"], "base64")
            data = base64.b64decode(payload["content"], validate=True)
            return {"sha": git("hash-object", "-w", "--stdin", data=data, raw=True)[1].decode("ascii").strip()}
        if path == "trees" and method == "POST":
            env = {"GIT_INDEX_FILE": str(self.root / "api-index")}
            git("read-tree", payload["base_tree"], env=env)
            entries = "".join(f"{entry['mode'] if entry['sha'] else '0'} "
                              f"{entry['sha'] or '0' * 40}\t{entry['path']}\0" for entry in payload["tree"])
            git("update-index", "-z", "--index-info", data=entries.encode(), raw=True, env=env)
            return {"sha": git("write-tree", env=env)[1]}
        if path == "commits" and method == "POST":
            self.assertEqual(set(payload), {"tree", "message", "parents"}, "GitHub supplies identity and signature")
            parents = [arg for parent in payload["parents"] for arg in ("-p", parent)]
            env = {f"GIT_{who}_{key}": value for who in ("AUTHOR", "COMMITTER")
                   for key, value in (("NAME", "GitHub App"), ("EMAIL", "app@example.invalid"))}
            head = git("commit-tree", payload["tree"], *parents, "-m", payload["message"], env=env)[1]
            self.signed_commits[head] = self.can_sign
            return {"sha": head, "verification": {"verified": self.can_sign}}
        if path.startswith("commits/") and method == "GET":
            head = path.removeprefix("commits/")
            return {"sha": head, "verification": {"verified": self.signed_commits.get(head, False)}}
        if path == "refs" and method == "POST":
            git("update-ref", payload["ref"], payload["sha"], "0" * 40)
            return {}
        if path.startswith("ref/heads/") and method == "GET":
            ref = "refs/" + path.removeprefix("ref/")
            return {"object": {"sha": git("rev-parse", ref)[1]}}
        if path.startswith("refs/heads/") and method == "PATCH":
            self.assertIs(payload["force"], False)
            old = git("rev-parse", path)[1]
            git("merge-base", "--is-ancestor", old, payload["sha"])
            git("update-ref", path, payload["sha"], old)
            return {}
        self.fail(f"Unexpected GitHub Git request {method} {path}")

    def api(self, path, *, method="GET", payload=None, paginate=False):
        git_route = f"repos/{CATALOG}/git/"
        if path.startswith(git_route):
            return self.git_api(path.removeprefix(git_route), method, payload)
        route = f"repos/{CATALOG}/pulls"
        if path.startswith(f"repos/{CATALOG}/actions/workflows/ci.yml/"):
            self.assertIn(f"event=pull_request&head_sha={self.pr['head']['sha']}", path)
            return {"workflow_runs": [{"head_branch": self.pr["head"]["ref"], "head_sha": self.pr["head"]["sha"],
                                       "html_url": "https://github.com/owner/catalog/actions/runs/1"}]}
        if path.startswith(route + "?state=open") and paginate:
            if self.pr:
                self.pr["head"]["sha"] = self.git(self.remote, "rev-parse", self.pr["head"]["ref"])[1]
            return [self.pr] if self.pr else []
        if path.startswith(route + "?state=closed"):
            return []
        if path == route and method == "POST":
            self.posts += 1
            branch = payload["head"]
            self.pr = {**payload, "number": 1, "html_url": "https://github.com/owner/catalog/pull/1",
                       "head": {"ref": branch, "repo": {"full_name": CATALOG}}}
        elif path == route + "/1" and method == "PATCH":
            self.pr.update(payload)
        else:
            self.fail(f"Unexpected GitHub request {method} {path}")
        self.pr["head"]["sha"] = self.git(self.remote, "rev-parse", self.pr["head"]["ref"])[1]
        return self.pr

    def test_new_release_updates_one_pr_and_preserves_catalog_edits(self):
        pins.promote(FORK, CATALOG, "v1.0.0-rev.1", self.first)
        branch = self.pr["head"]["ref"]
        self.git(self.catalog, "fetch", "origin", branch)
        self.git(self.catalog, "switch", "-c", branch, "FETCH_HEAD")
        self.write(self.catalog, "guide.md", self.initial_guide.replace("First line", "A catalog-specific fix"))
        self.git(self.catalog, "add", "guide.md")
        self.git(self.catalog, "commit", "-m", "Fix the guide")
        self.git(self.catalog, "push", "origin", branch)
        guide = self.git(self.catalog, "rev-parse", "HEAD")[1]
        self.pr["body"] += "\n\nKeep this review note."
        self.git(self.catalog, "switch", "main")
        self.write(self.catalog, "guide.md", self.initial_guide.replace("Last line", "A change on main"))
        self.git(self.catalog, "rm", "obsolete.md")
        self.git(self.catalog, "add", "guide.md")
        self.git(self.catalog, "commit", "-m", "Update main")
        self.git(self.catalog, "push", "origin", "main")

        second = self.release("v1.0.0-rev.2")
        pins.promote(FORK, CATALOG, "v1.0.0-rev.2", second)
        head = self.pr["head"]["sha"]
        pins.promote(FORK, CATALOG, "v1.0.0-rev.2", second)
        self.assertEqual(self.pr["head"]["sha"], head)
        self.assertEqual(self.posts, 1)
        self.assertEqual(self.pr["title"], "Pin the catalog to Lab v1.0.0-rev.2")
        self.assertEqual(self.pr["body"].count("<!-- fork-release-pin -->"), 1)
        self.assertIn("Keep this review note.", self.pr["body"])
        config = json.loads(self.git(self.remote, "show", f"{head}:.github/standard.json")[1])
        self.assertEqual(config["lab"]["ref"], second)
        self.assertIn("A catalog-specific fix", self.git(self.remote, "show", f"{head}:guide.md")[1])
        self.assertIn("A change on main", self.git(self.remote, "show", f"{head}:guide.md")[1])
        self.assertNotIn("obsolete.md", self.git(self.remote, "ls-tree", "--name-only", head)[1].splitlines())
        main = self.git(self.remote, "rev-parse", "main")[1]
        self.assertEqual(self.git(self.remote, "show", "-s", "--format=%P", head)[1].split(), [guide, main])
        self.assertIs(self.signed_commits[head], True)
        self.git(self.remote, "merge-base", "--is-ancestor", guide, head)
        self.git(self.remote, "merge-base", "--is-ancestor", "main", head)

        self.git(self.lab, "switch", "--detach", self.first)
        pins.promote(FORK, CATALOG, "v1.0.0-rev.1", self.first)
        self.assertEqual(self.git(self.remote, "rev-parse", branch)[1], head)
        self.assertEqual(self.posts, 1)

    def test_unverified_commit_leaves_the_branch_and_pr_unpublished(self):
        self.can_sign = False
        with self.assertRaisesRegex(ValueError, "did not verify the signature"):
            pins.promote(FORK, CATALOG, "v1.0.0-rev.1", self.first)
        self.assertEqual(self.git(self.remote, "for-each-ref", "--format=%(refname)", "refs/heads")[1], "refs/heads/main")
        self.assertEqual(self.posts, 0)

    def test_the_release_tag_must_match_the_checked_out_commit(self):
        with self.assertRaisesRegex(ValueError, "both point to the published commit"):
            pins.promote(FORK, CATALOG, "v1.0.0", self.first)
        self.assertEqual(self.posts, 0)

    def test_retry_opens_the_pr_from_the_already_pushed_branch(self):
        def unavailable(path, **options):
            if options.get("method") == "POST" and path.endswith("/pulls"):
                raise ValueError("GitHub did not create the pull request")
            return self.api(path, **options)

        with mock.patch.object(pins, "api", side_effect=unavailable):
            with self.assertRaisesRegex(ValueError, "did not create the pull request"):
                pins.promote(FORK, CATALOG, "v1.0.0-rev.1", self.first)
        branch = "lab/pin-v1.0.0-rev.1"
        pushed = self.git(self.remote, "rev-parse", branch)[1]
        self.assertIs(self.signed_commits[pushed], True)
        pins.promote(FORK, CATALOG, "v1.0.0-rev.1", self.first)
        self.assertEqual(self.pr["head"]["sha"], pushed)
        self.assertEqual(self.posts, 1)


class CatalogCITest(unittest.TestCase):
    def test_waits_for_ci_for_the_exact_branch_and_commit(self):
        head = "a" * 40
        branch = "lab/pin-v1.0.0"
        runs = [{"head_branch": "another-branch", "head_sha": head}, {"head_branch": branch, "head_sha": "b" * 40}]
        match = {"head_branch": branch, "head_sha": head, "html_url": "https://example.invalid/ci"}
        with mock.patch.object(pins, "api", side_effect=[
            {"workflow_runs": runs}, {"workflow_runs": [*runs, match]},
        ]) as api, mock.patch.object(pins.time, "sleep"):
            self.assertEqual(pins.ci_run(CATALOG, branch, head), match["html_url"])
            self.assertEqual(api.call_count, 2)

    def test_reports_when_github_does_not_start_a_run(self):
        with mock.patch.object(pins, "api", return_value={"workflow_runs": []}):
            with self.assertRaisesRegex(ValueError, "did not queue catalog CI"):
                pins.ci_run(CATALOG, "lab/pin-v1.0.0", "a" * 40, timeout=0)
