"""Reusable Guardrails of Agent Management (Secure > Guardrails), from seed/aim/guardrails/*.yaml.

A file is one Guardrail of the environment: its name, phase, API types, the guardrail policies of its sequence, and the
LLM proxies that turn it on. On 4.14 a Guardrail is for an LLM proxy only (`apiTypes: [llm-proxy]`), on the request or
the response. The seed creates it, writes its policies, deploys it, then turns it on for each named LLM proxy of
seed/apim (and of aim/llm-proxies). A second run writes only when the stored Guardrail or a proxy's sequence differs.

    name: ACME Hotels prompt check
    description: Blocks credential-shaped strings before the hotels models
    phase: REQUEST                 # REQUEST or RESPONSE
    apiTypes: [llm-proxy]          # only llm-proxy is writable on 4.14
    policies:
      - name: Block AWS access keys
        policy: guardrail-llm-rule
        enabled: true
        configuration: {pattern: "AKIA[0-9A-Z]{16}", action: BLOCK}
    proxies:                       # LLM proxy API names that turn this Guardrail on (its phase)
      - ACME Hotels LLMs

Guardrails live under `/gamma/.../guardrails` (not under the AIM module). Turning one on for a proxy is
`PUT /modules/aim/llm-proxies/{id}/guardrails` with the whole sequence of each phase. A removal turns the Guardrail
off on every proxy that still names it, undeploys it, then deletes it.
"""

from .common import (SeedError, adopted, created, files, forget, has_seed, items, load, log, making, owned, record,
                     recorded)
from .gamma import CATALOG, Gamma

SECTION = "aim-guardrails"
FOLDERS = ("aim/guardrails",)
ORDER = ["guardrail"]
LABELS = {"guardrail": "guardrails"}
# What Gamma stores of a Guardrail besides its id and lifecycle
CONTENT = ("name", "description", "phase", "apiTypes", "policies")
PHASES = ("REQUEST", "RESPONSE")
API_TYPES = ("llm-proxy",)   # writable on 4.14; others may be read
POLICY_KEYS = ("name", "policy", "enabled", "configuration")


def invalid(path, problem):
    return SeedError(f"{path}: {problem}")


def policy_of(path, spec):
    if not isinstance(spec, dict) or not spec.get("name") or not spec.get("policy"):
        raise invalid(path, "each policy needs a name and a policy id (guardrail-llm-rule)")
    unknown = [str(key) for key in spec if key not in POLICY_KEYS]
    if unknown:
        raise invalid(path, f"policy '{spec['name']}' cannot say {', '.join(unknown)}: only {', '.join(POLICY_KEYS)}")
    if "enabled" in spec and not isinstance(spec["enabled"], bool):
        raise invalid(path, f"policy '{spec['name']}': enabled is true or false")
    if "configuration" in spec and not isinstance(spec["configuration"], dict):
        raise invalid(path, f"policy '{spec['name']}': configuration is a mapping")
    return {"name": spec["name"], "policy": spec["policy"], "enabled": spec.get("enabled", True),
            "configuration": spec.get("configuration") or {}}


def body_of(path, spec):
    if not isinstance(spec, dict) or not spec.get("name"):
        raise invalid(path, "a Guardrail needs a name")
    phase = spec.get("phase", "REQUEST")
    if phase not in PHASES:
        raise invalid(path, f"phase is {' or '.join(PHASES)}")
    api_types = spec.get("apiTypes") or ["llm-proxy"]
    if not isinstance(api_types, list) or not api_types or any(t not in API_TYPES for t in api_types):
        raise invalid(path, f"apiTypes is a list of {', '.join(API_TYPES)}")
    policies = [policy_of(path, p) for p in (spec.get("policies") or [])]
    if not policies:
        raise invalid(path, "policies lists at least one guardrail policy (a Guardrail cannot be deployed empty)")
    if len({p["name"] for p in policies}) != len(policies):
        raise invalid(path, "two policies have the same name")
    proxies = spec.get("proxies") or []
    if not isinstance(proxies, list) or not all(isinstance(name, str) and name for name in proxies):
        raise invalid(path, "proxies is a list of LLM proxy API names")
    if len(set(proxies)) != len(proxies):
        raise invalid(path, "an LLM proxy is named twice")
    body = {"name": spec["name"], "phase": phase, "apiTypes": api_types, "policies": policies}
    if "description" in spec:
        if not isinstance(spec["description"], str):
            raise invalid(path, "description is a text")
        body["description"] = spec["description"]
    return body, proxies


def policies_of(found):
    return [{"name": p.get("name"), "policy": p.get("policy"), "enabled": p.get("enabled", True),
             "configuration": p.get("configuration") or {}} for p in found.get("policies") or []]


def differs(found, body):
    for key, value in body.items():
        if key == "policies":
            if policies_of(found) != value:
                return True
        elif found.get(key) != value:
            return True
    return False


def llm_proxy_id(name):
    """The id of an LLM proxy this seed imported under that API name."""
    found = next((x["id"] for x in created() if (x["product"], x["kind"], x["name"]) == ("apim", "api", name)), None)
    if found is None:
        raise SeedError(f"No LLM proxy named '{name}' was imported by this seed: aim/guardrails turns a Guardrail on "
                        "for an LLM proxy of seed/apim/apis")
    return found


class Guardrails:
    def __init__(self):
        self.g = Gamma()
        # Guardrails are on the environment root of Gamma, not under /modules/aim
        self.api = self.g._client(self.g.gamma_url, f"/gamma{self.g.scope}")
        self.aim = self.g.aim

    def connect(self):
        self.g.connect(SECTION, lambda: self.api.get("/guardrails", params={"perPage": 1}), "Guardrails")

    def etag(self, guardrail_id):
        answer = self.api.get(f"/guardrails/{guardrail_id}")
        return answer.headers.get("ETag") or f'"{answer.json().get("version", "*")}"'

    def find(self, name):
        live = self.api.rows("/guardrails", CATALOG)
        named = [row for row in live if row.get("name") == name]
        ours = {x["id"] for x in created() if (x["product"], x["kind"]) == (SECTION, "guardrail")}
        found = next((row for row in named if row["id"] in ours), None)
        if named and found is None and len(named) == 1 and adopted(SECTION, "guardrail", name, named[0]["id"]):
            found = named[0]
        if named and found is None:
            raise SeedError(f"The Guardrail '{name}' exists and was not created by this playground: rename or delete it, "
                            "the seed leaves it alone")
        return found

    def create(self, body):
        return self.api.post("/guardrails", json={key: body[key] for key in ("name", "description", "phase", "apiTypes")
                                                  if key in body}).json()

    def write(self, guardrail_id, body):
        """Replace the Guardrail (policies included). If-Match is required; `*` overwrites the current revision."""
        self.api.put(f"/guardrails/{guardrail_id}", json=body, headers={"If-Match": "*"})

    def deploy(self, guardrail_id):
        self.api.post(f"/guardrails/{guardrail_id}/_deploy")

    def undeploy(self, guardrail_id):
        self.api.post(f"/guardrails/{guardrail_id}/_undeploy", expect=(200, 204, 404, 409))

    def delete(self, guardrail_id):
        self.api.delete(f"/guardrails/{guardrail_id}", headers={"If-Match": "*"})

    def sequence_of(self, proxy_id):
        return self.aim.get(f"/llm-proxies/{proxy_id}/guardrails").json()

    def apply_turn_on(self, proxy_id, guardrail_id, phase):
        """Put the Guardrail into the proxy's sequence for its phase, keeping the other phase and the order of the rest."""
        current = self.sequence_of(proxy_id)
        request = [ref.get("guardrailId") for ref in current.get("request") or []]
        response = [ref.get("guardrailId") for ref in current.get("response") or []]
        if phase == "REQUEST":
            if guardrail_id in request:
                return False
            request = [*request, guardrail_id]
        else:
            if guardrail_id in response:
                return False
            response = [*response, guardrail_id]
        self.aim.put(f"/llm-proxies/{proxy_id}/guardrails", json={"request": request, "response": response})
        return True

    def turn_off(self, proxy_id, guardrail_id):
        current = self.sequence_of(proxy_id)
        request = [ref.get("guardrailId") for ref in current.get("request") or [] if ref.get("guardrailId") != guardrail_id]
        response = [ref.get("guardrailId") for ref in current.get("response") or [] if ref.get("guardrailId") != guardrail_id]
        before_req = [ref.get("guardrailId") for ref in current.get("request") or []]
        before_res = [ref.get("guardrailId") for ref in current.get("response") or []]
        if request == before_req and response == before_res:
            return False
        self.aim.put(f"/llm-proxies/{proxy_id}/guardrails", json={"request": request, "response": response})
        return True

    def apply(self, path, spec):
        body, proxies = body_of(path, spec)
        name = body["name"]
        found = self.find(name)
        if found is None:
            with making(SECTION, "guardrail", LABELS["guardrail"], name, missing=True):
                made = self.create(body)
                self.write(made["id"], body)
                self.deploy(made["id"])
                record(SECTION, "guardrail", LABELS["guardrail"], name, made["id"], phase=body["phase"],
                       proxies=proxies)
            log(SECTION, f"✓ Guardrail created: {name}")
            guardrail_id = made["id"]
        else:
            guardrail_id = found["id"]
            detail = self.api.get(f"/guardrails/{guardrail_id}").json()
            if differs(detail, body):
                self.write(guardrail_id, body)
                self.deploy(guardrail_id)
                log(SECTION, f"✓ Guardrail updated: {name}")
            elif detail.get("lifecycleState") == "UNDEPLOYED":
                self.deploy(guardrail_id)
                log(SECTION, f"✓ Guardrail deployed: {name}")
            else:
                log(SECTION, f"Guardrail up to date: {name}")
            if not recorded(SECTION, "guardrail", guardrail_id):
                record(SECTION, "guardrail", LABELS["guardrail"], name, guardrail_id, phase=body["phase"],
                       proxies=proxies)
        for proxy_name in proxies:
            proxy_id = llm_proxy_id(proxy_name)
            if self.apply_turn_on(proxy_id, guardrail_id, body["phase"]):
                log(SECTION, f"  ✓ On for LLM proxy '{proxy_name}' ({body['phase'].lower()})")
            else:
                log(SECTION, f"  On for LLM proxy '{proxy_name}' already")


def seed():
    if not has_seed(*FOLDERS):
        return
    guardrails = Guardrails()
    guardrails.connect()
    for path in files("aim", "guardrails"):
        guardrails.apply(path, load(path))


def remove(records):
    mine = owned(records, SECTION, ORDER)
    if not mine:
        return
    guardrails = Guardrails()
    guardrails.connect()
    for x in mine:
        for proxy_name in x.get("proxies") or []:
            try:
                proxy_id = llm_proxy_id(proxy_name)
            except SeedError:
                continue
            if guardrails.turn_off(proxy_id, x["id"]):
                log(SECTION, f"  Off on LLM proxy '{proxy_name}'")
        guardrails.undeploy(x["id"])
        guardrails.delete(x["id"])
        forget(x)
        log(SECTION, f"✓ Deleted Guardrail '{x['name']}'")
