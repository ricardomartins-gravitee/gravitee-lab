"""Stage a Compose bind on an isolated host and route playground actions to its saved engine."""

from base64 import b64encode
from hashlib import sha256
from pathlib import Path
import shutil
import subprocess
from unittest.mock import patch

from lab_ui.runtimes import deployments, docker, ssh_docker, targets
from lab_ui.runtimes.model import Target
from lab_ui.server import remote_playgrounds
from tests import Case

KEY = "gravitee-rt-0123456789abcdef"
PID = "local/remote-hello"
ENDPOINT = "ssh://demo@demo.example:2222"
FIXTURE = Path(__file__).parent / "fixtures" / "remote-hello"


class SSHDocker(Case):
    def test_context_parsing_and_filtering_never_contacts_an_engine(self):
        self.assertEqual(ssh_docker.ssh_args(ENDPOINT)[-6:], ["-l", "demo", "-p", "2222", "--", "demo.example"])
        bad = ("ssh://localhost", "ssh://user@127.0.0.2", "ssh://[::1]", "ssh://example/var/run/docker.sock",
               "tcp://demo.example:2376", "ssh://-oProxyCommand=anything", "ssh://user:password@example")
        for endpoint in bad:
            with self.subTest(endpoint=endpoint), self.assertRaises(ValueError):
                ssh_docker.ssh_args(endpoint)
        rows = [{"Name": "desktop-linux", "DockerEndpoint": "unix:///var/run/docker.sock"},
                {"Name": "demo-vm", "DockerEndpoint": ENDPOINT}]
        with patch.object(docker, "contexts", return_value=rows), patch.object(docker, "command") as command:
            self.assertEqual(docker.remote_contexts(), ["demo-vm"])
        command.assert_not_called()

    def test_a_context_for_the_local_engine_is_rejected_even_behind_an_ssh_alias(self):
        with patch.object(docker, "output", return_value=[{"Endpoints": {"docker": {"Host": ENDPOINT}}}]), \
                patch.object(docker, "command", return_value="local-engine") as command, \
                patch.object(docker, "_local_engines", return_value=["local-engine"]):
            with self.assertRaisesRegex(ValueError, "on this machine"):
                docker.Docker().probe(Target("docker", "demo-vm", remote=True))
        self.assertEqual(command.call_count, 1)
        self.assertIn("info", command.call_args.args[0])

    def test_stage_uses_only_private_files_and_retries_with_same_contents(self):
        root = self.folder()
        local = root / "playground"
        local.mkdir()
        source = local / "index.html"
        source.write_bytes(b"<h1>Remote playground</h1>\n")
        names = {str(source): "input-0"}
        digest = {str(source): sha256(source.read_bytes()).hexdigest()}
        archive = ssh_docker.files_for(local, names, digest)
        path = root / "remote" / KEY
        path.parent.mkdir()
        stage = ["sh", "-c", ssh_docker.STAGE, "sh", str(path)]
        for _ in range(2):
            subprocess.run(stage, input=b64encode(archive), capture_output=True, check=True)
            self.assertEqual((path / "input-0").read_bytes(), source.read_bytes())
        private = local / ".env"
        private.write_text("FAKE=VALUE")
        with self.assertRaisesRegex(ValueError, "credentials"):
            ssh_docker.files_for(local, {str(private): "input-0"}, {})
        source.write_bytes(b"Changed")
        with self.assertRaisesRegex(ValueError, "changed"):
            ssh_docker.files_for(local, names, digest)
        with patch.object(ssh_docker, "run", wraps=lambda endpoint, script, *args: subprocess.run(
                ["sh", "-c", script, "sh", *args], capture_output=True, check=True)):
            ssh_docker.clear(ENDPOINT, str(path), names.values())
        self.assertFalse(path.exists())

    def test_playground_lifecycle_keeps_a_single_owned_plan_on_its_saved_engine(self):
        root = self.folder(targets)
        source = root / ".lab" / "catalogs" / "local" / "playgrounds" / "remote-hello"
        shutil.copytree(FIXTURE, source)
        self.patch(deployments, "STATE", root / ".lab" / "deployments")
        self.patch(targets, "remote_contexts", return_value=["demo-vm"])
        target = targets.add({"name": "Demo VM", "provider": "docker", "context": "demo-vm", "remote": True})
        self.assertTrue(target["remote"])
        config = {"services": {"remote-hello": {"image": "nginx:1.28-alpine", "ports": [
            {"host_ip": "127.0.0.1", "published": "9071", "target": 80, "protocol": "tcp"}],
            "volumes": [{"type": "bind", "source": str(source / "index.html"), "target": "/usr/share/nginx/html/index.html",
                         "read_only": True}]}}, "networks": {"default": {}}}
        source_read = self.patch(remote_playgrounds, "_source", return_value=(source, config))
        provider = remote_playgrounds.DOCKER
        self.patch(provider, "probe", return_value={"endpoint": ENDPOINT, "engine": "remote-engine"})
        owned = self.patch(provider, "_owned", return_value={kind: [] for kind in docker.KINDS})
        self.patch(ssh_docker, "directory", side_effect=lambda endpoint, key: "/home/demo/.gravitee-lab-runtime/" + key)
        copy = self.patch(ssh_docker, "stage")
        compose_run = self.patch(provider, "_run")
        key = remote_playgrounds.start(PID, target["id"])["id"]
        self.assertEqual(remote_playgrounds.start(PID, target["id"])["id"], key)
        self.assertEqual(source_read.call_count, 1)
        saved = deployments.read(deployments.STATE, key)
        service = saved.payload["compose"]["services"]["remote-hello"]
        self.assertEqual(service["labels"][docker.OWNER], key)
        self.assertTrue(service["volumes"][0]["source"].startswith(f"/home/demo/.gravitee-lab-runtime/{key}/"))
        self.assertNotIn("published", service["ports"][0])
        self.assertEqual(saved.target.context, "demo-vm")
        self.assertTrue(saved.target.remote)
        self.assertEqual(compose_run.call_args.args[1:], ("up", "-d"))
        self.assertEqual(copy.call_count, 2)
        with self.assertRaisesRegex(ValueError, "saved remote"):
            local = targets.add({"name": "Local", "provider": "docker", "context": "default"})
            remote_playgrounds.start(PID, local["id"])
        row = {"Config": {"Labels": {"com.docker.compose.service": "remote-hello"}}, "Id": "owned",
               "NetworkSettings": {"Ports": {"80/tcp": [{"HostIp": "127.0.0.1", "HostPort": "32774"}]}},
               "State": {"Status": "running", "Running": True}}
        owned.return_value["container"] = [row]
        forward = self.patch(ssh_docker, "tunnel", return_value=49900)
        with self.assertRaisesRegex(ValueError, "not published"):
            remote_playgrounds.open_port(PID, key, "remote-hello", 32775)
        forward.assert_not_called()
        self.assertEqual(remote_playgrounds.open_port(PID, key, "remote-hello", 32774)["url"], "http://127.0.0.1:49900/")
        forward.assert_called_once_with(ENDPOINT, key, 32774)
        cmd = self.patch(docker, "command")
        remote_playgrounds.stop(PID, key)
        cmd.assert_called_once_with(["docker", "--host", ENDPOINT, "container", "stop", "owned"], timeout=120)
        row["State"]["Running"] = False
        preview = remote_playgrounds.remove(PID, key, None)
        with self.assertRaisesRegex(ValueError, "changed"):
            remote_playgrounds.remove(PID, key, "invalid")
        clear = self.patch(ssh_docker, "clear")
        remote_playgrounds.remove(PID, key, preview["confirm"])
        clear.assert_called_once()
        self.assertFalse(deployments.record(deployments.STATE, key).exists())
