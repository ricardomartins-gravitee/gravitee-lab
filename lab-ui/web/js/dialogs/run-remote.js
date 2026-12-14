// A playground's named remote Docker targets and the deployments it started there.

import { $, api, esc, loading, setHTML } from "../core.js";
import { selectField } from "../components/combo.js";
import { confirmDialog, statusHtml } from "../components/ui.js";
import { field } from "./form.js";

const dialog = document.createElement("dialog");
dialog.className = "create-dialog platform-dialog";
dialog.setAttribute("aria-labelledby", "run-remote-title");
dialog.innerHTML = `<div class="dialog-head"><h2 id="run-remote-title"></h2></div>
  ${field("run-remote-target", "Docker target", '<select id="run-remote-target"></select>')}
  <div data-remote-body></div>
  <p class="create-problem" role="alert" data-remote-error hidden></p>
  <div class="dialog-actions"><button class="btn" type="button" data-remote-close>Close</button>
    <button class="btn primary" type="button" data-remote-act="start">Start</button></div>`;
document.body.append(dialog);
const target = $("#run-remote-target", dialog), body = $("[data-remote-body]", dialog);
const problem = $("[data-remote-error]", dialog), start = $('[data-remote-act="start"]', dialog);
selectField(target);

let pid, view, services, selected, busy, sequence = 0;

function showError(message = "") {
  problem.textContent = message;
  problem.hidden = !message;
}

function paint() {
  const running = services?.some((row) => row.state === "running");
  start.disabled = !!(busy || !target.value || view?.unavailable || (running && services.every((row) => row.state === "running")));
  const why = view?.unavailable || (!view?.targets.length ? "Add a remote Docker target in Runtimes" : "");
  if (busy) {
    setHTML(body, `<p role="status">${loading(busy)}</p>`);
    return;
  }
  if (!selected) {
    setHTML(body, why ? `<p class="field-note">${esc(why)}${!view?.targets.length ? ' <a href="#/runtime-targets">Open Runtimes</a>' : ""}</p>` : "");
    return;
  }
  const ports = services?.flatMap((row) => row.state === "running" ? row.ports
    .filter((p) => p.host === "127.0.0.1" && p.target.endsWith("/tcp"))
    .map((p) => `<button type="button" class="btn" data-remote-act="open" data-service="${esc(row.name)}" data-port="${p.port}">Open ${esc(row.name)} (${esc(p.target.split("/")[0])})</button>`) : []) || [];
  setHTML(body, `<div class="dialog-actions">${ports.join("")}
    <button class="btn" type="button" data-remote-act="stop"${services && !running ? " disabled" : ""}>Stop</button>
    <button class="btn" type="button" data-remote-act="remove"${running ? ' disabled data-tip="Stop the deployment first"' : ""}>Delete deployment</button></div>
    ${services?.map((row) => `<p class="field-note">${esc(row.name)} ${statusHtml(row.state === "running" ? "running" : "stopped", row.state === "running" ? "Running" : "Stopped")}</p>`).join("") || ""}`);
}

async function inspect() {
  const mine = ++sequence;
  selected = view?.deployments.find((entry) => entry.target === target.value);
  services = null;
  busy = selected ? "Reading deployment" : "";
  paint();
  try {
    if (selected) {
      const answer = await api(`/api/playgrounds/${pid}/remote/${selected.id}`);
      if (mine === sequence) services = answer.services;
    }
  } catch (error) {
    if (mine === sequence) showError(error.message);
  } finally {
    if (mine === sequence) { busy = ""; paint(); }
  }
}

async function refresh(choice = target.value) {
  const mine = ++sequence;
  busy = "Reading remote targets";
  target.closest(".field").hidden = true;
  paint();
  try {
    const answer = await api(`/api/playgrounds/${pid}/remote`);
    if (mine !== sequence) return;
    view = answer;
    setHTML(target, view.targets.length ? view.targets.map((row) => `<option value="${esc(row.id)}">${esc(row.name)} (${esc(row.context)})</option>`).join("")
      : '<option value="">No remote Docker targets</option>');
    target.value = view.targets.some((row) => row.id === choice) ? choice : view.targets[0]?.id ?? "";
    target.closest(".field").hidden = false;
    await inspect();
  } catch (error) {
    if (mine === sequence) { busy = ""; showError(error.message); paint(); }
  }
}

const verbs = { start: "Starting playground", stop: "Stopping playground", remove: "Reviewing deployment", open: "Opening port" };
async function action(verb, button) {
  if (busy || button.disabled || !target.value || (verb !== "start" && !selected)) return;
  showError();
  const mine = ++sequence, choice = target.value;
  // Reserve the browser tab while the click still grants permission to open it.
  const tab = verb === "open" ? window.open("", "_blank") : null;
  if (tab) tab.opener = null;
  target.closest(".field").hidden = true;
  busy = verbs[verb];
  paint();
  try {
    if (verb === "start") await api(`/api/playgrounds/${pid}/remote`, { target: choice });
    else if (verb === "stop") await api(`/api/playgrounds/${pid}/remote/${selected.id}/stop`, {});
    else if (verb === "open") {
      const result = await api(`/api/playgrounds/${pid}/remote/${selected.id}/open`, { service: button.dataset.service, port: Number(button.dataset.port) });
      if (tab) tab.location = result.url;
      else showError(`Open ${result.url}`);
    } else if (verb === "remove") {
      const route = `/api/playgrounds/${pid}/remote/${selected.id}/remove`;
      const { confirm, removes } = await api(route, {});
      if (mine !== sequence) return;
      const summary = Object.entries(removes).map(([kind, ids]) => `${ids.length} ${kind}${ids.length === 1 ? "" : "s"}`).join(", ");
      if (await confirmDialog({ title: "Delete remote deployment", text: `Delete ${summary} and its staged files on ${selected.context}.`,
        action: "Delete deployment", danger: true })) await api(route, { confirm });
    }
  } catch (error) {
    if (tab) tab.close();
    if (mine === sequence) showError(error.message);
  } finally {
    if (mine === sequence) await refresh(choice);
  }
}

target.addEventListener("change", () => { showError(); inspect(); });
dialog.addEventListener("close", () => { sequence++; });
dialog.addEventListener("click", (event) => {
  if (event.target.closest("[data-remote-close]")) return dialog.close();
  const button = event.target.closest("[data-remote-act]");
  if (button) action(button.dataset.remoteAct, button);
  if (event.target.closest('a[href="#/runtime-targets"]')) dialog.close();
});

export function runRemote(item) {
  pid = item.id;
  selected = services = view = null;
  $("#run-remote-title", dialog).textContent = `Run ${item.name} on…`;
  showError();
  dialog.showModal();
  refresh("");
}
