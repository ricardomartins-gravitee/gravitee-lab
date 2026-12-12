// Named independent runtimes are created inside a playground. Normal playgrounds always use the shared platform.
import { $, esc, api, store, router } from "../core.js";
import { effectsDialog, planRows, toast, SANDBOX_SETTINGS_LABEL } from "../components/ui.js";
import { runJob } from "../activity/jobs.js";
import { field, formDialog, note } from "./form.js";

let creating = null, choices = [];
const FRESH = "__fresh__";   // Catalog ids cannot contain underscores, so this cannot name a clone source.
const openCreate = formDialog("runtime-create", field("runtime-create-name", "Name",
  '<div class="search"><input id="runtime-create-name" maxlength="60" required></div>')
  + field("runtime-create-source", "Start from", '<select id="runtime-create-source" required></select>')
  + note("runtime-create-note"),
  { key: "new:runtime", verb: "create", label: "Create sandbox" },
  () => {
    const source = $("#runtime-create-source").value;
    return api(`/api/playgrounds/${creating.id}/runtimes`, { name: $("#runtime-create-name").value.trim(),
      ...(source === FRESH ? { mode: "fresh" } : { mode: "clone", source }) });
  },
  async (created) => {
    if (created.job) await runJob(() => Promise.resolve(created.job), { key: `playground:${created.id}`, verb: "create" });
    await store.refresh(); router.go(`#/playgrounds/${created.id}`);
  }, () => choices.find((row) => row.id === $("#runtime-create-source").value)?.reason || "");

function showCopyNote() {
  const source = choices.find((row) => row.id === $("#runtime-create-source").value), note = $("#runtime-create-note");
  note.hidden = !source;
  if (source) {
    note.textContent = source.private ? "Briefly pauses the source containers to copy their data. The copy stays stopped."
      : "Copies all Shared data, including other playgrounds. Briefly pauses Shared containers. The copy stays stopped.";
  } else {
    note.textContent = "";
  }
}
$("#runtime-create-source").addEventListener("input", showCopyNote);

export async function createRuntime(item, current = null) {
  try {
    const options = await api(`/api/playgrounds/${item.id}/runtimes`);
    creating = item;
    choices = options.sources || [];
    openCreate(`Create sandbox for ${item.name}`, () => {
      $("#runtime-create-name").value = "";
      const select = $("#runtime-create-source");
      select.innerHTML = `<option value="${FRESH}">Fresh from playground</option>` + choices.map((row) =>
        `<option value="${esc(row.id)}">Clone ${esc(row.name)}${row.reason ? " — " + esc(row.reason) : ""}</option>`).join("");
      select.value = current && choices.some((row) => row.id === current && !row.reason) ? current : FRESH;
      showCopyNote();
    });
  } catch (error) { toast(error.message, true); }
}

export const sandboxActionLabel = (verb) => verb === "apply" ? SANDBOX_SETTINGS_LABEL : verb[0].toUpperCase() + verb.slice(1);

async function sandboxActionRows(item, verb) {
  const syncing = verb === "apply";
  const path = verb === "start" ? `/api/playgrounds/${item.id}/check` : `/api/runtimes/${item.id}/check?action=${verb}`;
  const checks = await api(path);
  if (checks.blocked != null) throw new Error(checks.blocked);
  const rows = planRows(checks.dialog || {});
  rows.push(...checks.checks.filter((row) => row.state === "warn").map((row) => ({
    label: row.name, items: [row.detail], hint: row.help, note: true,
  })));
  if (checks.dialog?.scope) rows.push({ label: "Containers", items: [checks.dialog.scope], note: true });
  rows.push({ label: "Keeps", items: [
    ...(syncing ? ["Sandbox data and ports", "Versions chosen in Images"] : ["All its data"]),
    "Other playgrounds and the shared platform",
  ], note: true });
  return rows;
}

export async function independentAction(item, verb) {
  try {
    if (verb === "update") return runJob(() => api(`/api/runtimes/${item.id}/update`, {}), { key: `playground:${item.id}`, verb });
    const syncing = verb === "apply", label = sandboxActionLabel(verb);
    const rows = verb === "start" || syncing ? await sandboxActionRows(item, verb)
      : [{ label: "Stops", items: ["Only this playground's platform and apps"] },
        { label: "Keeps", items: ["All its data", "Other playgrounds and the shared platform"], note: true }];
    const confirmed = await effectsDialog({ title: syncing ? `${label} for ${item.name}` : `${label} ${item.name}`,
      options: [{ value: true, rows,
        sub: syncing ? "This sandbox picks up the Lab’s saved settings and the source playground’s settings and configuration files." : "" }],
      action: () => label });
    if (!confirmed) return;
    const route = syncing || item.source === false ? `/api/runtimes/${item.id}/${verb}` : `/api/playgrounds/${item.id}/${verb}`;
    runJob(() => api(route, {}), { key: `playground:${item.id}`, verb: syncing ? "sync" : verb });
  } catch (error) { toast(error.message, true); }
}

function runtimeActionReason(runtime, verb) {
  const busy = store.wait(true);
  if (busy) return busy;
  if (!runtime?.prepared) return "Start this sandbox first";
  if (runtime.initialized === false) return "Start this sandbox successfully first";
  return verb === "update" && !runtime.running ? "Start this sandbox first" : "";
}

export const runtimeActionEntries = (item) => ["apply", "update"].map((verb) => {
  const { runtime } = item;
  const reason = runtimeActionReason(runtime, verb);
  let hint = "Takes effect on next Start";
  if (verb === "update") {
    hint = "Refresh images at saved versions";
  } else if (runtime?.running) {
    hint = "May recreate containers";
  }
  return { label: sandboxActionLabel(verb), hint, disabled: !!reason, reason,
    onSelect: () => independentAction(item, verb) };
});
