// Named provider connections. Nothing on this page starts or stops a workload.

import { $, api, esc, loading, setHTML } from "../core.js";
import { statusHtml, toast } from "../components/ui.js";
import { field, formDialog } from "../dialogs/form.js";

const URL = "/api/runtime-targets";
const input = (name, size, placeholder = "") => `<div class="search"><input id="target-${name}" maxlength="${size}"
  placeholder="${placeholder}" spellcheck="false" autocapitalize="off" required></div>`;

let page, addButton, load, error = "", data;
const testing = new Set();
const get = (name) => $(`#target-${name}`);
const providerName = (id) => data.providers.find((provider) => provider.id === id)?.name || id;

function checkLabel(id, check) {
  if (testing.has(id)) return loading("Testing connection");
  if (!check) return statusHtml("stopped", "Not tested", { quiet: true });
  const at = new Date(check.at).toLocaleString();
  return statusHtml(check.ok ? "running" : "issue", check.ok ? "Reachable" : "Check failed",
    { tip: [check.reason, `Tested ${at}`].filter(Boolean) });
}

function targetRow({ id, name, provider, context, namespace, check }) {
  return `<tr>
    <td><strong>${esc(name)}</strong></td>
    <td>${esc(providerName(provider))}</td>
    <td><code>${esc(context)}</code>${namespace ? `<div class="sub">Namespace <code>${esc(namespace)}</code></div>` : ""}</td>
    <td data-target-check="${esc(id)}" role="status">${checkLabel(id, check)}</td>
    <td><button type="button" class="btn" data-test-target="${esc(id)}"
      aria-label="Test connection for ${esc(name)}"${testing.has(id) ? ' aria-disabled="true"' : ""}>Test connection</button></td>
  </tr>`;
}

function draw() {
  addButton.disabled = !data;
  const targets = $("[data-targets]", page);
  if (!data) {
    setHTML(targets, error
      ? `<div class="empty"><span role="alert">${esc(error)}</span><button type="button" class="btn" data-retry-targets>Retry</button></div>`
      : `<div class="empty" role="status">${loading("Reading runtime targets")}</div>`);
    return;
  }
  setHTML(targets, data.targets.length ? `<div class="table-wrap"><table class="table" aria-labelledby="runtime-targets-title">
    <thead><tr><th scope="col">Name</th><th scope="col">Provider</th><th scope="col">Context</th>
    <th scope="col">Last check</th><th scope="col">Actions</th></tr></thead>
    <tbody>${data.targets.map(targetRow).join("")}</tbody></table></div>` : '<div class="empty">No runtime targets yet</div>');
  setHTML($("[data-runtime-providers]", page), `<table class="table" aria-labelledby="runtime-providers-title">
    <thead><tr><th scope="col">Provider</th><th scope="col">Availability</th></tr></thead>
    <tbody>${data.providers.map(({ name }) => `<tr><td><strong>${esc(name)}</strong></td>
      <td><span class="pill">Built in</span></td></tr>`).join("")}</tbody></table>`);
}

function show() {
  if (data || load) return;
  error = "";
  draw();
  load = api(URL).then((answer) => { data = answer; }).catch((err) => { error = err.message; }).finally(() => {
    load = null;
    draw();
  });
}

function updateFields() {
  const docker = get("provider").value === "docker";
  for (const key of ["kubeconfig", "namespace"]) {
    get(key).disabled = docker;
    get(key).closest(".field").hidden = docker;
  }
}

async function testConnection(button) {
  const id = button.dataset.testTarget, row = data.targets.find((target) => target.id === id);
  if (!row || testing.has(id)) return;
  const key = CSS.escape(id);
  const paint = () => setHTML($(`[data-target-check="${key}"]`, page), checkLabel(id, row.check));
  testing.add(id);
  button.setAttribute("aria-disabled", "true");
  paint();
  try {
    row.check = await api(`/api/runtime-targets/${id}/test`, {});
  } catch (err) {
    toast(err.message, true);
  } finally {
    testing.delete(id);
    $(`[data-test-target="${key}"]`, page)?.removeAttribute("aria-disabled");
    paint();
  }
}

function init(root) {
  page = root;
  root.innerHTML = `<div class="page-head"><div class="page-title"><h1>Runtimes</h1></div>
    <div class="page-actions"><button class="btn primary" type="button" data-add-target aria-haspopup="dialog" disabled>Add target</button></div></div>
    <div class="runtime-configuration">
      <section class="card" aria-labelledby="runtime-targets-title">
        <div class="card-head"><h2 id="runtime-targets-title">Targets</h2></div><div data-targets></div>
      </section>
      <section class="card" aria-labelledby="runtime-providers-title">
        <div class="card-head"><h2 id="runtime-providers-title">Providers</h2></div><div class="table-wrap" data-runtime-providers></div>
      </section>
    </div>`;
  addButton = $("[data-add-target]", root);
  const open = formDialog("add-runtime-target",
    field("target-name", "Name", input("name", 80)) +
    field("target-provider", "Provider", '<select id="target-provider" required></select>') +
    field("target-context", "Context", input("context", 256)) +
    field("target-kubeconfig", "Kubeconfig path", input("kubeconfig", 4096, "~/.kube/config")) +
    field("target-namespace", "Namespace", input("namespace", 63)),
    { key: "runtime-target:add", verb: "add", label: "Add target" },
    () => api(URL, Object.fromEntries(["name", "provider", "context", "kubeconfig", "namespace"]
      .filter((key) => !get(key).disabled).map((key) => [key, get(key).value.trim()]))),
    (target) => {
      data.targets.push(target);
      data.targets.sort((a, b) => a.name.localeCompare(b.name));
      draw();
      toast("Runtime target added");
    });
  get("provider").addEventListener("input", updateFields);
  addButton.addEventListener("click", () => open("Add runtime target", () => {
    setHTML(get("provider"), data.providers.map(({ id, name }) => `<option value="${esc(id)}">${esc(name)}</option>`).join(""));
    get("provider").selectedIndex = 0;
    for (const key of ["name", "context", "kubeconfig", "namespace"]) get(key).value = "";
    updateFields();
  }));
  root.addEventListener("click", (event) => {
    const button = event.target.closest("[data-test-target]");
    if (button) testConnection(button);
    else if (event.target.closest("[data-retry-targets]")) show();
  });
}

export const runtimeTargetsPage = { id: "runtime-targets", pattern: /^#\/runtime-targets$/, nav: "runtime-targets", title: "Runtimes", init, show };
