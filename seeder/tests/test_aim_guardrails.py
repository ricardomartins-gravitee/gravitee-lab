"""Reusable Guardrails (Secure > Guardrails) from seed/aim/guardrails/: created, given their policies, deployed, and
turned on for the LLM proxies the file names."""

import itertools
import re

from lab_seeder import aim_guardrails
from lab_seeder import common
from lab_seeder.testkit import Seed

GAMMA = "/gamma/organizations/DEFAULT/environments/DEFAULT"
AIM = GAMMA + "/modules/aim"
GUARDRAILS = GAMMA + "/guardrails"

FILE = """\
name: Hotels prompt check
description: Blocks credential-shaped strings
phase: REQUEST
apiTypes: [llm-proxy]
policies:
  - name: Block AWS access keys
    policy: guardrail-llm-rule
    enabled: true
    configuration: {pattern: "AKIA[0-9A-Z]{16}", action: BLOCK}
proxies:
  - ACME Hotels LLMs
"""


class World:
    def __init__(self):
        self.next_id = itertools.count(1)
        self.guardrails = {}
        self.sequences = {"api-llm": {"request": [], "response": []}}

    def routes(self):
        return {
            ("GET", GUARDRAILS): lambda call: (200, {"data": list(self.guardrails.values()),
                                                     "pagination": {"page": 1, "perPage": 200,
                                                                    "totalCount": len(self.guardrails)}}),
            ("POST", GUARDRAILS): self.create,
            ("GET", re.compile(GUARDRAILS + "/[^/]+$")): self.read,
            ("PUT", re.compile(GUARDRAILS + "/[^/]+$")): self.replace,
            ("DELETE", re.compile(GUARDRAILS + "/[^/]+$")): self.delete,
            ("POST", re.compile(GUARDRAILS + "/[^/]+/_deploy")): self.deploy,
            ("POST", re.compile(GUARDRAILS + "/[^/]+/_undeploy")): self.undeploy,
            ("GET", re.compile(AIM + "/llm-proxies/[^/]+/guardrails")): self.sequence,
            ("PUT", re.compile(AIM + "/llm-proxies/[^/]+/guardrails")): self.save_sequence,
        }

    def create(self, call):
        body = {**call.json, "id": f"g-{next(self.next_id)}", "lifecycleState": "UNDEPLOYED", "version": 1,
                "policies": []}
        self.guardrails[body["id"]] = body
        return 201, body, {"ETag": '"1"'}

    def read(self, call):
        found = self.guardrails[call.path.rsplit("/", 1)[-1]]
        return 200, found, {"ETag": f'"{found["version"]}"'}

    def replace(self, call):
        gid = call.path.rsplit("/", 1)[-1]
        found = self.guardrails[gid]
        found.update(call.json)
        found["version"] = found.get("version", 1) + 1
        found["lifecycleState"] = "UNDEPLOYED" if found.get("lifecycleState") == "DEPLOYED" else found.get(
            "lifecycleState", "UNDEPLOYED")
        return 200, found, {"ETag": f'"{found["version"]}"'}

    def delete(self, call):
        self.guardrails.pop(call.path.rsplit("/", 1)[-1], None)
        return 204, None

    def deploy(self, call):
        gid = call.path.rstrip("/").rsplit("/", 2)[-2]
        found = self.guardrails[gid]
        found["lifecycleState"] = "DEPLOYED"
        return 200, found

    def undeploy(self, call):
        gid = call.path.rstrip("/").rsplit("/", 2)[-2]
        found = self.guardrails.get(gid)
        if found:
            found["lifecycleState"] = "UNDEPLOYED"
        return 200, found or {}

    def sequence(self, call):
        proxy = call.path.split("/")[-2]
        return 200, self.sequences.setdefault(proxy, {"request": [], "response": []})

    def save_sequence(self, call):
        proxy = call.path.split("/")[-2]
        body = call.json
        self.sequences[proxy] = {
            "request": [{"guardrailId": i} for i in body.get("request") or []],
            "response": [{"guardrailId": i} for i in body.get("response") or []],
        }
        return 200, self.sequences[proxy]


class Guardrails(Seed):
    def setUp(self):
        super().setUp()
        self.world = World()
        self.platform.add(self.world.routes())
        common.record("apim", "api", "APIs", "ACME Hotels LLMs", "api-llm")
        self.seed_files({"aim/guardrails/hotels-prompt-check.yaml": FILE})

    def test_a_guardrail_is_created_deployed_and_turned_on(self):
        aim_guardrails.seed()
        [gid] = list(self.world.guardrails)
        found = self.world.guardrails[gid]
        self.assertEqual(found["name"], "Hotels prompt check")
        self.assertEqual(found["policies"][0]["policy"], "guardrail-llm-rule")
        self.assertEqual(found["lifecycleState"], "DEPLOYED")
        self.assertEqual(self.world.sequences["api-llm"]["request"], [{"guardrailId": gid}])

    def test_a_second_run_writes_nothing(self):
        aim_guardrails.seed()
        self.platform.calls.clear()
        aim_guardrails.seed()
        self.assertEqual(self.platform.changes(), [])

    def test_an_update_rewrites_and_redeploys(self):
        aim_guardrails.seed()
        self.seed_files({"aim/guardrails/hotels-prompt-check.yaml": FILE.replace("AKIA[0-9A-Z]{16}", "ghp_[A-Za-z0-9]{36}")})
        self.platform.calls.clear()
        aim_guardrails.seed()
        [gid] = list(self.world.guardrails)
        self.assertEqual(self.world.guardrails[gid]["policies"][0]["configuration"]["pattern"], "ghp_[A-Za-z0-9]{36}")
        self.assertEqual(self.world.guardrails[gid]["lifecycleState"], "DEPLOYED")

    def test_a_removal_turns_it_off_and_deletes_it(self):
        aim_guardrails.seed()
        aim_guardrails.remove(common.created())
        self.assertEqual(self.world.guardrails, {})
        self.assertEqual(self.world.sequences["api-llm"]["request"], [])

    def test_a_file_without_policies_stops_before_any_call(self):
        self.seed_files({"aim/guardrails/hotels-prompt-check.yaml": "name: Empty\nphase: REQUEST\npolicies: []\n"})
        with self.assertRaisesRegex(common.SeedError, "policies lists at least one"):
            aim_guardrails.seed()
        self.assertEqual(self.world.guardrails, {})
