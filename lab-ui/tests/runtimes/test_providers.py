"""The runtime providers bind actions to a target and refuse unowned resources."""

import copy
from dataclasses import asdict, replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from lab_ui.runtimes import cli, docker, kubernetes
from lab_ui.runtimes.model import OWNER, Plan, Target

DEPLOYMENT = "gravitee-rt-" + "a" * 16
KTARGET = Target("kubernetes", "proof", "/test-config", "playground")
DTARGET = Target("docker", "desktop-linux")
DIRECTORY = "/tmp/workload"


def kube_job():
    return {"apiVersion": "batch/v1", "kind": "Job", "metadata": {"name": "seed"},
            "spec": {"template": {"spec": {"containers": [{"name": "seed", "image": "fixture"}]}}}}


class DockerProvider(unittest.TestCase):
    def test_configuration_only_adds_project_ownership_and_tracks_read_only_inputs(self):
        with TemporaryDirectory() as work:
            base = Path(work).resolve()
            file = base / "in.txt"
            file.write_text("example")
            config = {"services": {"app": {"image": "fixture", "volumes": [
                {"type": "bind", "source": str(file), "target": "/data", "read_only": True},
            ]}}, "networks": {"default": {}}, "volumes": {"data": {}}}
            fingerprints = docker._config(config, DEPLOYMENT, base)
        self.assertEqual(set(fingerprints), {str(file)})
        self.assertEqual(config["networks"]["default"]["name"], DEPLOYMENT + "_default")
        self.assertEqual(config["services"]["app"]["labels"][OWNER], DEPLOYMENT)

    def test_external_storage_and_host_privileges_are_refused(self):
        for attribute, value in (
                ("container_name", "gio-apim"),
                ("network_mode", "host"),
                ("privileged", True),
                ("ports", [{"published": "8082", "target": 8082}]),
                ("volumes", [{"type": "bind", "source": "/tmp/foreign", "target": "/mount"}])):
            with self.subTest(attribute=attribute):
                spec = {"services": {"app": {"image": "fixture", attribute: value}}}
                with self.assertRaises(ValueError):
                    docker._config(spec, DEPLOYMENT, Path(DIRECTORY))
        with self.assertRaisesRegex(ValueError, "project-owned"):
            docker._config({"services": {"app": {"image": "fixture"}}, "volumes": {"db": {"external": True}}},
                           DEPLOYMENT, Path(DIRECTORY))

    def test_inherited_dollar_strings_are_escaped_for_compose(self):
        self.assertEqual(docker._escape({"entry": ["${NOT_REEVALUATED}", "literal"]}),
                         {"entry": ["$${NOT_REEVALUATED}", "literal"]})

    def test_remote_daemon_and_reassigned_local_engine_are_refused(self):
        adapter = docker.Docker()
        with patch.object(docker, "output", return_value=[{"Endpoints": {"docker": {"Host": "ssh://remote"}}}]):
            with self.assertRaisesRegex(ValueError, "local Docker"):
                adapter.probe(DTARGET)
        plan = Plan(DEPLOYMENT, DTARGET, {"engine": "first"}, DIRECTORY, {})
        with patch.object(adapter, "probe", return_value={"engine": "second"}), patch.object(docker, "command") as run:
            with self.assertRaisesRegex(ValueError, "engine changed"):
                adapter.stop(plan)
            run.assert_not_called()

    def test_connection_check_uses_only_the_selected_local_daemon_and_compose_version(self):
        local = [{"Endpoints": {"docker": {"Host": "unix:///tmp/engine.sock"}}}]
        with patch.object(docker, "output", return_value=local) as output, patch.object(
                docker, "command", return_value="engine-id") as run:
            docker.Docker().check_connection(DTARGET)
        output.assert_called_once_with(["docker", "context", "inspect", "--", "desktop-linux"])
        self.assertEqual(run.call_args_list[0].args[0], ["docker", "--context", "desktop-linux", "info", "--format", "{{.ID}}"])
        self.assertEqual(run.call_args_list[1].args[0][-2:], ["version", "--short"])

    def test_same_project_resource_without_deployment_label_is_refused(self):
        adapter = docker.Docker()
        plan = Plan(DEPLOYMENT, DTARGET, {"engine": "one"}, DIRECTORY, {"compose": {"services": {"app": {}}}})
        container = {"Id": "foreign", "Config": {"Labels": {docker.PROJECT: DEPLOYMENT, "com.docker.compose.service": "app"}}}
        with patch.object(adapter, "probe", return_value=plan.identity), patch.object(
                docker, "command", return_value="foreign") as run, patch.object(docker, "output", return_value=[container]):
            with self.assertRaisesRegex(ValueError, "does not belong"):
                adapter.stop(plan)
        self.assertEqual(run.call_count, 1)
        self.assertNotIn("stop", run.call_args.args[0])

    def test_remove_checks_all_ids_before_removing_anything(self):
        adapter = docker.Docker()
        with patch.object(adapter, "_owned", return_value={"container": [], "network": [], "volume": [{"Name": "new"}]}), \
                patch.object(docker, "command") as run:
            with self.assertRaisesRegex(ValueError, "changed"):
                adapter.remove(None, {"container": [], "network": [], "volume": ["old"]})
        run.assert_not_called()


class KubernetesProvider(unittest.TestCase):
    def test_connection_check_reads_the_selected_namespace_with_the_checked_config(self):
        with TemporaryDirectory() as directory:
            file = Path(directory) / "config"
            file.touch()
            target = replace(KTARGET, kubeconfig=str(file))
            config = {"users": [{"user": {"token": "private"}}]}
            with patch.object(kubernetes, "output", side_effect=[config, {"metadata": {"uid": "ns-id"}}]) as output:
                kubernetes.Kubernetes().check_connection(target)
            read, check = output.call_args_list
            self.assertEqual(read.args[0][1:7], ["--kubeconfig", str(file), "--context", "proof", "--namespace", "playground"])
            self.assertEqual(check.args[0][1:], ["--kubeconfig", "/dev/stdin", "--context", "proof", "--namespace", "playground",
                                                "get", "--raw", "/api/v1/namespaces/playground"])
            self.assertEqual(json.loads(check.kwargs["data"]), config)

    def test_connection_check_never_uses_a_kubeconfig_that_can_run_a_credential_helper(self):
        with TemporaryDirectory() as directory:
            file = Path(directory) / "config"
            file.touch()
            target = replace(KTARGET, kubeconfig=str(file))
            for key in ("exec", "auth-provider"):
                with self.subTest(key=key), patch.object(kubernetes, "output", return_value={"users": [{"user": {key: {}}}]}) as output:
                    with self.assertRaisesRegex(ValueError, "credential plugins"):
                        kubernetes.Kubernetes().check_connection(target)
                    self.assertEqual(output.call_count, 1)

    def test_namespaced_workload_and_service_selector_are_bound_to_deployment(self):
        service = {"apiVersion": "v1", "kind": "Service", "metadata": {"name": "backend"},
                   "spec": {"selector": {"app": "backend"}}}
        workload = {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": "backend"},
                    "spec": {"selector": {"matchLabels": {"app": "backend"}},
                             "template": {"metadata": {"labels": {"app": "backend"}}, "spec": {"containers": []}}}}
        with patch.object(kubernetes, "_documents", return_value=[workload, service, kube_job()]):
            objects = kubernetes._objects(Path(DIRECTORY), KTARGET, DEPLOYMENT)
        self.assertEqual([o["kind"] for o in objects], ["Service", "Deployment", "Job"])
        self.assertTrue(all(o["metadata"]["namespace"] == "playground" for o in objects))
        self.assertEqual(objects[0]["spec"]["selector"][OWNER], DEPLOYMENT)
        self.assertEqual(objects[1]["spec"]["selector"]["matchLabels"][OWNER], DEPLOYMENT)
        self.assertEqual(objects[2]["spec"]["template"]["metadata"]["labels"][OWNER], DEPLOYMENT)

    def test_objects_are_not_allowed_to_escape_the_deployment(self):
        variants = []
        for modify in (
                lambda o: o.update(kind="ClusterRole"),
                lambda o: o["metadata"].update(namespace="other"),
                lambda o: o["metadata"].update(ownerReferences=[{}]),
                lambda o: o["spec"]["template"]["spec"].update(hostNetwork=True),
                lambda o: o["spec"]["template"]["spec"].update(volumes=[{"name": "host", "hostPath": {"path": "/"}}])):
            doc = kube_job()
            modify(doc)
            variants.append(doc)
        for doc in variants:
            with self.subTest(doc=doc), patch.object(kubernetes, "_documents", return_value=[doc]):
                with self.assertRaises(ValueError):
                    kubernetes._objects(Path(DIRECTORY), KTARGET, DEPLOYMENT)

    def test_foreign_object_blocks_start_before_any_mutation(self):
        adapter = kubernetes.Kubernetes()
        job = kube_job()
        plan = Plan(DEPLOYMENT, KTARGET, {"namespace_uid": "first"}, DIRECTORY, [job])
        foreign = copy.deepcopy(job)
        foreign["metadata"].update(namespace="playground", uid="abc")
        with patch.object(adapter, "probe", return_value=plan.identity), patch.object(
                kubernetes, "output", return_value=foreign), patch.object(kubernetes, "command") as run:
            with self.assertRaisesRegex(ValueError, "not owned"):
                adapter.start(plan)
        run.assert_not_called()

    def test_delete_uses_only_expected_uid_and_namespace(self):
        adapter = kubernetes.Kubernetes()
        job = kube_job()
        job["metadata"]["uid"] = "uid"
        route = "/apis/batch/v1/namespaces/playground/jobs/seed"
        plan = Plan(DEPLOYMENT, KTARGET, {}, DIRECTORY, [job])
        with patch.object(adapter, "_owned", return_value={route: job}), patch.object(kubernetes, "command") as run:
            adapter.remove(plan, {route: "uid"})
        args = run.call_args.args[0]
        self.assertEqual(args[:7], ["kubectl", "--kubeconfig", "/test-config", "--context", "proof", "--namespace", "playground"])
        self.assertEqual(args[-4:], ["--raw", route, "-f", "-"])
        self.assertEqual(json.loads(run.call_args.kwargs["data"])["preconditions"], {"uid": "uid"})


class Commands(unittest.TestCase):
    def test_change_of_target_requires_a_different_plan_and_cannot_reuse_confirmation(self):
        with TemporaryDirectory() as d:
            path = Path(d)
            first = Plan(DEPLOYMENT, DTARGET, {"engine": "one"}, DIRECTORY, {})
            second = Plan("gravitee-rt-" + "b" * 16, KTARGET, {"namespace_uid": "b"}, DIRECTORY, [])
            for plan in (first, second):
                (path / (plan.id + ".json")).write_text(json.dumps(asdict(plan)))
            a = cli._args(["--state-dir", d, "remove", first.id])
            with patch.object(cli.PROVIDERS["docker"], "inspect", return_value={"removes": {}}):
                token = cli._deploy(a)["confirm"]
            b = cli._args(["--state-dir", d, "remove", second.id, "--confirm", token])
            with patch.object(cli.PROVIDERS["kubernetes"], "inspect", return_value={"removes": {}}), patch.object(
                    cli.PROVIDERS["kubernetes"], "remove") as remove:
                with self.assertRaisesRegex(ValueError, "does not match"):
                    cli._deploy(b)
            remove.assert_not_called()
