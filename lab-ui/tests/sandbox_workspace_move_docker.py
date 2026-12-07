"""Disposable-repo rehearsal for physically moving an installed Lab with existing sandboxes."""

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from lab_ui.docker import compose
from tests import runtime_clone_docker


class WorkspaceMoveDocker(runtime_clone_docker.RuntimeCloneDocker):
    test_shared_and_private_clones_copy_complete_storage_and_preserve_the_source = None

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="lab-move-target-")
        self.addCleanup(temp.cleanup)
        self.workspace = Path(temp.name).resolve() / "Workspaces/Ricardo-Demos"
        self.workspace.mkdir(parents=True)
        super().setUp()

    def git(self, root, *args):
        return subprocess.check_output(["git", "-C", str(root), *args], text=True, stderr=subprocess.STDOUT).strip()

    def make_lab(self):
        super().make_lab()
        core = self.root / "docker-compose.yml"
        config = json.loads(core.read_text())
        for service in config["services"].values():
            for mount in service.get("volumes", []):
                if mount["type"] == "bind":
                    mount["source"] = "./" + str(Path(mount["source"]).relative_to(self.root))
        core.write_text(json.dumps(config))

    def cleanup_lab(self):
        # Docker Desktop cannot chown Git's read-only loose objects in the disposable
        # bind mount. Make those fixture files writable before the inherited handback.
        for root in (self.root, self.linked):
            for file in (root / ".git/objects").glob("*/*"):
                if file.is_file() and not file.is_symlink():
                    file.chmod(0o600)
        super().cleanup_lab()

    def volume_identity(self, project):
        names = self.raw_command(["docker", "volume", "ls", "--format", "{{.Name}}",
                                  "--filter", "label=com.docker.compose.project=" + project]).split()
        return {name: self.raw_command(["docker", "volume", "inspect", name, "--format", "{{.CreatedAt}}"])
                for name in names}

    def seed_proof(self, letter):
        source = self.linked / "playgrounds/a"
        return Path(self.metadata(letter)["binds"][str((source / ".state").resolve())]) / "created.json"

    def create_data(self, letter):
        self.current = letter
        self.job(f"/api/playgrounds/{self.instances[letter]}/start", {})
        api = self.api("a")["id"]
        app = self.consumer_app("Move proof " + letter)["id"]
        subscription = self.consumer_sub("a", {"id": app})
        key = next(row["key"] for row in self.consumer_keys(subscription) if not row["revoked"])
        self.assert_key_access("a", key, True)
        runtime = self.runtime_command(letter)
        self.command([*runtime, "exec", "-T", "redis", "redis-cli", "SET", "move-sentinel", letter])
        self.command([*runtime, "exec", "-T", "redis", "redis-cli", "SAVE"])
        self.command([*runtime, "exec", "-T", "a-backend", "sh", "-c", "printf '%s' \"$1\" > /data/move-proof", "fixture", letter])
        return api, app, subscription, key, self.seed_proof(letter).read_bytes()

    def verify_data(self, letter, proof, previous):
        self.current = letter
        self.job(f"/api/playgrounds/{self.instances[letter]}/start", {})
        api, app, subscription, key, seed = proof
        current = self.metadata(letter)
        self.assertEqual(current["project"], previous["project"])
        self.assertEqual(current["ports"], previous["ports"])
        self.assertEqual(self.api("a")["id"], api)
        self.assertEqual(self.consumer("/applications/" + app)["id"], app)
        self.assertEqual(self.management(self.sub_path(subscription))["status"], "ACCEPTED")
        self.assertIn(key, [row["key"] for row in self.consumer_keys(subscription)])
        self.assert_key_access("a", key, True)
        self.assertEqual(self.seed_proof(letter).read_bytes(), seed)
        runtime = self.runtime_command(letter)
        self.assertEqual(self.command([*runtime, "exec", "-T", "redis", "redis-cli", "GET", "move-sentinel"]), letter)
        self.assertEqual(self.command([*runtime, "exec", "-T", "a-backend", "cat", "/data/move-proof"]), letter)
        self.job(f"/api/playgrounds/{self.instances[letter]}/stop", {})
        cleanup = self.json(self.lab + f"/api/runtimes/{self.instances[letter]}/cleanup", "POST",
                            {"operation": "containers", "check": True})
        self.assertTrue(cleanup["removes"]["containers"], "cleanup still recognizes the moved project's stopped containers")
        print(f"Verified sandbox {letter}: same ports, API, application, subscription, key, seed state, Redis and writable files", flush=True)

    def relocate(self):
        old_root, old_linked = self.root, self.linked
        new_root, new_linked = self.workspace / "gravitee-lab", self.workspace / "linked-catalog"
        old_targets = {link.name: link.resolve().relative_to(old_linked)
                       for link in (old_linked / "playgrounds").iterdir() if link.is_symlink()}
        self.process.terminate()
        self.process.wait(timeout=30)
        self.output.close()
        del self.process
        self.command([*compose.COMPOSE, "stop", "redis"])
        self.command([*compose.COMPOSE, "rm", "-f", "redis"])
        shutil.move(str(old_root), new_root)
        self.root = new_root
        shutil.move(str(old_linked), new_linked)
        self.linked = new_linked
        for name, target in old_targets.items():
            link = self.linked / "playgrounds" / name
            link.unlink()
            link.symlink_to(self.linked / target, target_is_directory=True)
        # Re-register the linked checkout as a folder catalog at its new path.
        # The saved sandbox records and Compose files stay as they were.
        catalog = new_root / ".lab/catalogs/linked"
        catalog.unlink()
        catalog.symlink_to(new_linked, target_is_directory=True)
        registry = new_root / ".lab/catalogs.json"
        config = json.loads(registry.read_text())
        config["catalogs"][0]["path"] = str(new_linked)
        registry.write_text(json.dumps(config))
        ref = new_linked / ".worktrees/relocation-check"
        self.git(new_linked, "worktree", "repair", str(ref))
        self.assertEqual(self.git(ref, "branch", "--show-current"), "move-check")
        self.assertEqual((ref / "uncommitted-note").read_text(), "keep my local work")
        self.assertEqual(self.git(new_root, "branch", "--show-current"), "main")
        self.assertFalse(old_root.exists())
        self.assertFalse(old_linked.exists())
        self.log = new_root / "lab.log"
        self.output = self.log.open("a", encoding="utf-8")
        self.process = subprocess.Popen([sys.executable, "lab-ui/server.py", "--no-open", "--port", self.lab.rsplit(":", 1)[1]],
                                        cwd=self.root, env=self.env, stdout=self.output, stderr=subprocess.STDOUT)
        self.until(lambda: self.request(self.lab + "/api/state")[0] == 200, "moved Lab HTTP server", timeout=120)

    def test_move_two_existing_sandboxes_and_the_linked_catalog(self):
        for root, file in ((self.root, "docker-compose.yml"), (self.linked, "catalog.yml")):
            self.git(root, "init", "-b", "main")
            self.git(root, "add", file)
            self.git(root, "-c", "user.name=Migration Test", "-c", "user.email=fixture@example.invalid",
                     "-c", "commit.gpgsign=false", "commit", "-m", "Create disposable fixture")
        worktree = self.linked / ".worktrees/relocation-check"
        self.git(self.linked, "worktree", "add", "-b", "move-check", str(worktree))
        (worktree / "uncommitted-note").write_text("keep my local work")
        self.instances = {"a": self.json(self.lab + "/api/playgrounds/@linked/a/runtimes", "POST",
                                         {"name": "Original sandbox", "mode": "fresh"})["id"]}
        print("Creating and populating the first disposable sandbox", flush=True)
        proofs = {"a": self.create_data("a")}
        self.instances["b"] = self.clone(self.instances["a"], "Cloned sandbox")
        self.job(f"/api/playgrounds/{self.instances['a']}/stop", {})
        print("Populating the cloned sandbox with its own data", flush=True)
        proofs["b"] = self.create_data("b")
        self.assertEqual(proofs["a"][0], proofs["b"][0], "the clone kept its Gravitee API identity")
        self.job(f"/api/playgrounds/{self.instances['b']}/stop", {})
        self.command([*compose.COMPOSE, "exec", "-T", "redis", "redis-cli", "SAVE"])
        metadata = {letter: self.metadata(letter) for letter in self.instances}
        projects = [self.name, *(row["project"] for row in metadata.values())]
        volumes = {project: self.volume_identity(project) for project in projects}
        self.assertTrue(all(volumes.values()))
        parent = self.linked / "playgrounds/a"
        source_config = (parent / "compose.yml").read_bytes()
        print("Moving the disposable Lab and catalog repositories with their existing volumes", flush=True)
        self.relocate()
        state = self.json(self.lab + "/api/state")
        self.assertTrue({*self.instances.values(), "@linked/a"} <= {row["id"] for row in state["playgrounds"]})
        self.assertEqual((self.root / ".lab/catalogs/linked").resolve(), self.linked)
        self.assertTrue((self.root / ".lab/catalogs/linked").is_symlink())
        self.assertTrue((self.linked / "playgrounds/a").is_symlink())
        self.assertEqual((self.linked / "playgrounds/a/compose.yml").read_bytes(), source_config)
        for letter in self.instances:
            self.verify_data(letter, proofs[letter], metadata[letter])
        self.command([*compose.COMPOSE, "up", "-d", "--wait", "redis"])
        self.assertEqual(self.command([*compose.COMPOSE, "exec", "-T", "redis", "redis-cli", "GET", "shared-sentinel"]), "keep-original")
        self.assertEqual({project: self.volume_identity(project) for project in projects}, volumes)
        print("Both sandboxes, original Docker volumes, Shared Redis, linked sources and Git worktree verified", flush=True)


if __name__ == "__main__":
    unittest.main()
