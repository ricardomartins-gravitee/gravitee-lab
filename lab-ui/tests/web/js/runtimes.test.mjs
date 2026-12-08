// Central runtime inventory, stopped/orphaned rows and exact two-stage data cleanup confirmation.
import assert from "node:assert/strict";
import { mock, test } from "node:test";
import { Ev, installDom, reply, text, isOff, offWhy } from "./dom-stub.mjs";

mock.timers.enable({ apis: ["setTimeout", "setInterval"] });
const calls = [];
let payload, requirements, holdRead = null, holdStorage = null, readFailure = false, cleanupReply = null;
const job = { id: "abcdef12", for: "playground:local/a", verb: "stop", title: "Cleanup", done: false, ok: null, phases: [], progress: null };
const cleanupJob = { ...job, verb: "delete", title: "Delete sandbox and data" };
const page = installDom({ fetch: async (path, options = {}) => {
  if (readFailure && !options.body && path.startsWith('/api/runtimes')) throw new Error('Offline');
  if (!options.body && path.startsWith("/api/runtimes")) {
    const held = /[?&](?:storage|refresh)=1/.test(path) ? holdStorage : holdRead;
    if (held) await held;
  }
  const body = options.body ? JSON.parse(options.body) : null;
  calls.push({ path, body });
  if (path.endsWith("/cleanup") && body && !body.check) return cleanupReply || reply(cleanupJob);
  const value = /\/api\/(?:playgrounds|runtimes)\/.+\/check/.test(path) ? requirements
    : path.startsWith("/api/runtimes/") && body?.check ? { fingerprint: "reviewed-resources", removes: {
    containers: ["own-app"], networks: ["own-net"], volumes: body.operation === "data" ? ["own-volume"] : [],
    folders: body.operation === "data" ? [".lab/runtimes/own"] : [],
    runtime: body.operation === "delete" ? ["Private A"] : [] }, keeps: ["Other sandboxes", "Catalog source and links"] }
    : path === "/api/state" ? store.state : body ? job : payload;
  return reply(value);
} });
globalThis.innerHeight = 900;
const logStreams = [];
globalThis.EventSource = class { constructor(url) { logStreams.push(url); } close() {} addEventListener() {} };
const { store, remember } = await import("../../../web/js/core.js");
const { runtimePanel } = await import("../../../web/js/components/runtimes.js");
const flush = async () => { for (let i = 0; i < 14; i += 1) await Promise.resolve(); };
const base = { blind: false, wait: "", docker: { error: null }, job: null, services: {}, links: [], addons: [], setups: [],
  playgrounds: [{ kind: "playground", id: "local/a", name: "Private A", on: false, runtime: { mode: "independent", prepared: true, running: false }, settings: [] }],
  platform: { name: "Platform", settings: [], start: { needed: false }, groups: [] } };
const privateRow = { id: "local/a", name: "Private A", mode: "independent", selected: true, prepared: true, source: true,
  containers: [], volumes: [{ name: "own-volume", bytes: 100 }], local_bytes: 100, volume_bytes: 100,
  ports: ["31000"], problem: null, state: "Stopped", running: 0, active: false, memory_bytes: 0, cpu_percent: 0,
  cleanup: { containers: { enabled: true }, data: { enabled: true }, delete: { enabled: true } } };
let root, panel, watchInventory = false;
store.subscribe((state) => { if (watchInventory) panel.render(state); });
async function show(rows = [privateRow], playground = null) {
  remember("runtime-expanded", "{}");
  store.state = structuredClone(base);
  store.error = null;
  store.offline = false;
  calls.length = 0;
  requirements = { checks: [], dialog: { starts: [] }, blocked: null };
  payload = { default: "independent", available: !rows.some((row) => row.state === "Unavailable"),
    runtimes: structuredClone(rows), shared_storage: [{ kind: "Images", bytes: 9000 }], problems: [] };
  root = page.doc.createElement("section");
  page.doc.body.append(root);
  panel = runtimePanel(root, playground);
  panel.show();
  await flush();
}
async function menu(label) {
  root.querySelector("[data-runtime-menu]").click();
  await flush();
  assert.doesNotMatch(text(page.ids.menu), /Rebuild/);
  const entry = page.ids.menu.querySelectorAll(".menu-item").find((el) => text(el).startsWith(label));
  assert.ok(entry, label);
  page.doc.dispatchEvent(new Ev("click", { target: entry }));
  await flush();
}
async function choice(yes) {
  page.ids.choice.returnValue = yes ? "ok" : "";
  page.ids.choice.onclose();
  await flush();
}
const posts = () => calls.filter((call) => call.body && !call.body.check);
const close = () => { panel.hide(); root.remove(); };

test("stopped and missing-source runtimes stay visible, with shared images counted separately", async () => {
  await show([{ ...privateRow, source: false }]);
  assert.match(text(root), /Private A/);
  assert.match(text(root), /Sandboxes/);
  assert.match(text(root), /Stopped/);
  assert.match(text(root), /Source unavailable/);
  assert.equal(root.querySelectorAll('a.btn').find((a) => a.getAttribute('aria-label') === 'Open sandbox Private A'), undefined);
  assert.ok(root.querySelectorAll('a.btn').find((a) => a.getAttribute('aria-label') === 'Containers of Private A'));
  const toolbar = root.querySelector(".runtime-toolbar");
  assert.ok(toolbar.querySelector("[data-runtime-refresh]"));
  assert.match(text(toolbar.querySelector(".runtime-summary")), /Images: 9 kB \(machine-wide\)/);
  const start = root.querySelector("[data-runtime-act]");
  assert.ok(isOff(start));
  assert.equal(offWhy(start), "Catalog source unavailable");
  close();
});

test("the empty inventory offers a playground button only on the Sandboxes page", async () => {
  for (const playground of [null, "local/a"]) {
    await show([], playground);
    const cell = root.querySelector("td[colspan]");
    assert.equal(cell.getAttribute("colspan"), "4");
    assert.match(text(cell), /No sandboxes yet/);
    const browse = cell.querySelector("a.btn");
    if (playground) {
      assert.equal(browse, null);
      assert.ok(root.querySelector("[data-runtime-create]"));
    } else {
      assert.equal(browse.getAttribute("href"), "#/playgrounds");
      assert.equal(text(browse), "Choose a playground");
    }
    close();
  }
});

test("each sandbox group labels its parent with a Playground pill", async () => {
  await show([{ ...privateRow, id: "runtime-demo", playground: "local/a", playground_name: "Source A", name: "Demo" },
    { ...privateRow, id: "runtime-orphan", playground: "local/b", playground_name: "Source B", source: false }]);
  const [available, unavailable] = root.querySelectorAll(".runtime-children");
  const heading = available.querySelector("h2");
  assert.equal(available.getAttribute("aria-labelledby"), heading.id);
  assert.equal(available.querySelector("th").getAttribute("aria-labelledby"), heading.id);
  assert.equal(heading.querySelector("a").getAttribute("href"), "#/playgrounds/local/a");
  assert.equal(text(heading.querySelector("a")), "Source A");
  assert.equal(text(heading.querySelector(".pill")), "Playground");
  assert.equal(available.querySelector("[data-runtime-create-for]").dataset.runtimeCreateFor, "local/a");
  assert.equal(unavailable.querySelector("h2 a"), null);
  assert.equal(text(unavailable.querySelector("h2 .pill")), "Playground");
  close();
});

test("Source playground navigates to the parent for named and legacy runtimes", async () => {
  for (const row of [{ ...privateRow, id: "runtime-demo", playground: "local/a" }, privateRow]) {
    await show([row]);
    location.hash = "#/containers";
    await menu("Source playground");
    assert.equal(location.hash, "#/playgrounds/local/a");
    assert.deepEqual(posts(), [], "navigation never starts or changes a runtime");
    close();
  }
});

test("Open sandbox targets the selected child's guide, while Source playground targets Shared", async () => {
  await show([{ ...privateRow, id: "runtime-demo", playground: "local/a", name: "Demo" }]);
  const open = root.querySelectorAll("a.btn").find((el) => el.getAttribute("aria-label") === "Open sandbox Demo");
  assert.equal(open.getAttribute("href"), "#/playgrounds/runtime-demo");
  location.hash = "#/containers";
  await menu("Open sandbox");
  assert.equal(location.hash, "#/playgrounds/runtime-demo");
  await menu("Source playground");
  assert.equal(location.hash, "#/playgrounds/local/a");
  assert.deepEqual(posts(), []);
  close();
});

test("runtime management links to scoped Containers without duplicating service controls", async () => {
  await show([{ ...privateRow, id: "runtime-demo", playground: "local/a", name: "Demo", services: [{ id: "api", ports: ["31000"] }] }]);
  const link = root.querySelectorAll('a.btn').find((a) => a.getAttribute('aria-label') === 'Containers of Demo');
  assert.equal(link.getAttribute("href"), "#/containers/runtime-demo");
  assert.equal(root.querySelector("[data-runtime-toggle]"), null);
  assert.equal(root.querySelector("[data-runtime-service-act]"), null);
  assert.deepEqual(posts(), []);
  close();
});

test("a failed inventory read settles instead of retaining Reading sandboxes", async () => {
  await show();
  close();
  readFailure = true;
  root = page.doc.createElement('section');
  page.doc.body.append(root);
  panel = runtimePanel(root);
  panel.show();
  await flush();
  assert.match(text(root), /Sandbox information unavailable/);
  assert.doesNotMatch(text(root), /Reading sandboxes/);
  readFailure = false;
  close();
});

test("offline management retains saved runtime names and leaves container navigation available", async () => {
  await show([{ ...privateRow, state: 'Unavailable', volume_bytes: null }]);
  store.state.docker.error = 'Docker is not reachable';
  store.state.wait = 'Docker is not reachable';
  panel.render(store.state);
  await flush();
  assert.match(text(root), /Private A/);
  assert.match(text(root), /Unavailable/);
  assert.equal(root.querySelectorAll('a.btn').find(a => a.getAttribute('aria-label') === 'Containers of Private A').getAttribute('href'), '#/containers/local%2Fa');
  assert.ok(isOff(root.querySelector('[data-runtime-act]')));
  close();
});

test("storage details show captured image references and exact identities", async () => {
  await show([{ ...privateRow, images: [{ service: "db", reference: "store:1", id: "sha256:captured" }] }]);
  root.querySelector("[data-runtime-details]").click();
  await flush();
  assert.match(text(page.ids["choice-list"]), /db: store:1 \(sha256:captured\)/);
  await choice(false);
  close();
});

test("Use Lab and playground settings explains the source and container effects before confirmation", async () => {
  for (const scope of ["Recreates changed running containers", "Settings take effect on the next Start"]) {
    await show();
    requirements.dialog.scope = scope;
    await menu("Use Lab and playground settings");
    assert.equal(calls.at(-1).path, "/api/runtimes/local/a/check?action=apply");
    assert.equal(text(page.ids["choice-title"]), "Use Lab and playground settings for Private A");
    assert.equal(text(page.ids["choice-ok"]), "Use Lab and playground settings");
    const details = text(page.ids["choice-list"]);
    assert.match(details, /the Lab’s saved settings and the source playground’s settings and configuration files/);
    assert.ok(details.includes(scope));
    assert.match(details, /Sandbox data and ports/);
    assert.match(details, /Versions chosen in Images/);
    assert.deepEqual(posts(), []);
    await choice(false);
    close();
  }
});

test("a stopped sandbox's Clone, Restart and Update give the same next step", async () => {
  await show();
  root.querySelector("[data-runtime-menu]").click();
  const entries = page.ids.menu.querySelectorAll(".menu-item");
  for (const label of ["Clone sandbox", "Restart", "Update"]) {
    const item = entries.find((entry) => text(entry).startsWith(label));
    assert.ok(isOff(item));
    assert.deepEqual(item.querySelectorAll(".menu-hint").map(text), ["Start this sandbox first"]);
  }
  const sync = entries.find((entry) => text(entry).startsWith("Use Lab and playground settings"));
  assert.ok(!isOff(sync));
  assert.equal(text(sync.querySelector(".menu-hint")), "Takes effect on next Start");
  close();
});

test("selectable sandbox menu actions describe what they do", async () => {
  await show([{ ...privateRow, running: 1 }]);
  store.state.playgrounds[0].runtime.running = true;
  root.querySelector("[data-runtime-menu]").click();
  const entries = page.ids.menu.querySelectorAll(".menu-item").filter((entry) => !isOff(entry));
  assert.ok(entries.length > 0);
  assert.ok(entries.every((entry) => text(entry.querySelector(".menu-hint"))));
  for (const [label, hint] of [["Use Lab and playground settings", "May recreate containers"], ["Update", "Refresh images at saved versions"]]) {
    const item = entries.find((entry) => text(entry).startsWith(label));
    assert.equal(text(item.querySelector(".menu-hint")), hint);
  }
  close();
});

test("Start and Use Lab and playground settings show warnings and help, and wait for confirmation", async () => {
  const { independentAction } = await import("../../../web/js/dialogs/runtimes.js");
  for (const verb of ["start", "apply"]) {
    await show();
    requirements.checks = [{ name: 'Model downloads <img src="x">', state: "warn", detail: "Not checked",
      help: "The gateway downloads its models on first deployment" }];
    const item = store.state.playgrounds[0];
    let asked = independentAction(item, verb);
    await flush();
    assert.match(text(page.ids["choice-list"]), /Model downloads <img src="x">/);
    assert.match(text(page.ids["choice-list"]), /Not checked/);
    assert.match(text(page.ids["choice-list"]), /first deployment/);
    assert.equal(page.ids["choice-list"].querySelectorAll("img").length, 0, "warning text is escaped");
    assert.deepEqual(posts(), [], "a warning does not start anything before confirmation");
    await choice(false);
    await asked;
    assert.deepEqual(posts(), [], "canceling starts nothing");
    asked = independentAction(item, verb);
    await flush();
    await choice(true);
    await asked;
    const route = verb === "start" ? "/api/playgrounds/local/a/start" : "/api/runtimes/local/a/apply";
    assert.deepEqual(posts().map(({ path, body }) => [path, body]), [[route, {}]], "only the selected sandbox changes");
    close();
  }
});

test("a sandbox preparation error still prevents confirmation and any action request", async () => {
  const { independentAction } = await import("../../../web/js/dialogs/runtimes.js");
  for (const verb of ["start", "apply"]) {
    await show();
    requirements = { checks: [{ name: "Model downloads", state: "warn", detail: "Not checked" },
      { name: "Sandbox", state: "warn", detail: "Unsupported mount" }], dialog: null, blocked: "Unsupported mount" };
    page.ids["choice-title"].textContent = "Previous dialog";
    await independentAction(store.state.playgrounds[0], verb);
    assert.equal(text(page.ids["choice-title"]), "Previous dialog", "no confirmation opens for an invalid plan");
    assert.match(text(page.ids.toasts), /Unsupported mount/);
    assert.deepEqual(posts(), []);
    close();
  }
});

test("container-only cleanup keeps data and sends exactly the reviewed fingerprint", async () => {
  await show();
  await menu("Delete containers, keep data");
  assert.deepEqual(posts(), []);
  assert.match(text(page.ids["choice-list"]), /own-app/);
  assert.match(text(page.ids["choice-list"]), /Other sandboxes/);
  assert.match(text(page.ids["choice-title"]), /Delete containers, keep data/);
  assert.match(text(page.ids["choice-list"]), /Start recreates containers/);
  assert.match(text(page.ids["choice-list"]), /Deletes containers/);
  await choice(true);
  mock.timers.tick(600);
  await flush();
  assert.deepEqual(posts().map(({ path, body }) => [path, body]), [["/api/runtimes/local/a/cleanup", { operation: "containers", fingerprint: "reviewed-resources" }]]);
  close();
});

test("data deletion waits for both the exact scope and typed confirmation; cancellation removes nothing", async () => {
  await show();
  await menu("Delete data, keep sandbox");
  assert.match(text(page.ids["choice-list"]), /own-volume/);
  assert.match(text(page.ids["choice-list"]), /\.lab\/runtimes\/own/);
  assert.deepEqual(posts(), []);
  await choice(true);
  assert.equal(page.ids["confirm-input"].placeholder, "Type delete to confirm");
  assert.match(text(page.ids["confirm-title"]), /Delete data, keep sandbox/);
  assert.match(text(page.ids["confirm-text"]), /next Start initializes fresh data/);
  assert.deepEqual(posts(), []);
  page.ids.confirm.returnValue = "";
  page.ids.confirm.onclose();
  await flush();
  assert.deepEqual(posts(), []);
  await menu("Delete sandbox and data");
  assert.match(text(page.ids["choice-list"]), /Deletes sandbox/);
  assert.doesNotMatch(text(page.ids["choice-list"]), /Deletes runtime/);
  await choice(false);
  assert.deepEqual(posts(), []);
  close();
});

test("deletion is visible before acknowledgment and is still shown when returning during the job", async () => {
  const sibling = { ...privateRow, id: "local/b", name: "Private B" };
  await show([privateRow, sibling]);
  watchInventory = true;
  page.ids.toasts.innerHTML = "";
  let accept;
  cleanupReply = new Promise((resolve) => { accept = resolve; });
  try {
    await menu("Delete sandbox and data");
    await choice(true);
    page.ids["confirm-input"].value = "delete";
    page.ids["confirm-input"].oninput();
    assert.equal(page.ids["confirm-ok"].disabled, false);
    page.ids.confirm.returnValue = "ok";
    page.ids.confirm.onclose();
    await flush();
    const statuses = () => root.querySelectorAll(".status-word").map(text);
    assert.deepEqual(statuses(), ["Deleting", "Stopped"]);
    assert.ok(isOff(root.querySelector("[data-runtime-act]")));
    assert.ok(isOff(root.querySelector("[data-runtime-menu]")));
    assert.doesNotMatch(text(page.ids.toasts), /Cleanup started/);
    store.state.job = cleanupJob;
    accept(reply(cleanupJob));
    await flush();
    mock.timers.tick(600);
    await flush();
    assert.match(text(page.ids.toasts), /Cleanup started for Private A/);
    assert.equal(text(page.ids["job-title"]), "Delete sandbox and data");
    assert.equal(store.pending.has(cleanupJob.for), false);

    panel.hide();
    panel.show();
    await flush();
    assert.deepEqual(statuses(), ["Deleting", "Stopped"]);
    payload.runtimes = [sibling];
    store.state.playgrounds = [];
    store.state.job = { ...cleanupJob, done: true, ok: true };
    store.notify();
    await flush();
    assert.deepEqual(statuses(), ["Stopped"]);
    assert.doesNotMatch(text(root), /Private A/);
  } finally {
    cleanupReply = null;
    watchInventory = false;
    close();
  }
});

test("a refused cleanup restores its row and shows the refusal", async () => {
  await show();
  watchInventory = true;
  page.ids.toasts.innerHTML = "";
  cleanupReply = reply({ error: "The sandbox changed after the preview" }, 409);
  try {
    await menu("Delete containers, keep data");
    await choice(true);
    mock.timers.tick(600);
    await flush();
    assert.equal(text(root.querySelector(".status-word")), "Stopped");
    assert.ok(!isOff(root.querySelector("[data-runtime-menu]")));
    assert.match(text(page.ids.toasts), /The sandbox changed after the preview/);
    assert.doesNotMatch(text(page.ids.toasts), /Cleanup started/);
  } finally {
    cleanupReply = null;
    watchInventory = false;
    close();
  }
});

test("a completed cleanup refreshes the inventory, and Refresh storage requests fresh sizes", async () => {
  await show();
  panel.render(store.state);
  await flush();
  const before = calls.length;
  store.state.job = { ...job, done: true, ok: true };
  panel.render(store.state);
  await flush();
  assert.ok(calls.length > before);
  root.querySelector("[data-runtime-refresh]").click();
  await flush();
  assert.equal(calls.at(-1).path, "/api/runtimes?refresh=1");
  close();
});


test("Containers can open before the initial Lab state arrives", async () => {
  await show();
  panel.hide();
  store.state = null;
  assert.doesNotThrow(() => panel.show());
  await flush();
  assert.match(text(root), /Private A/);
  store.state = structuredClone(base);
  panel.render(store.state);
  await flush();
  close();
});


test("returning to cached rows visibly refreshes sandbox information", async () => {
  await show();
  let release;
  holdRead = new Promise((resolve) => { release = resolve; });
  panel.hide();
  panel.show();
  await flush();
  assert.match(text(root), /Refreshing sandboxes/);
  assert.match(text(root), /Private A/);
  assert.ok(isOff(root.querySelector("[data-runtime-act]")));
  assert.ok(!isOff(root.querySelector("[data-runtime-menu]")), "navigation remains available during inventory reads");
  release();
  holdRead = null;
  await flush();
  assert.doesNotMatch(text(root), /Refreshing sandboxes/);
  assert.ok(!isOff(root.querySelector("[data-runtime-act]")));
  assert.ok(!isOff(root.querySelector("[data-runtime-menu]")));
  close();
});

test("storage measurements show progress in the toolbar without holding sandbox rows or their actions", async () => {
  let release;
  holdStorage = new Promise((resolve) => { release = resolve; });
  await show();
  assert.match(text(root), /Private A/);
  const status = root.querySelector(".runtime-refresh-status");
  assert.equal(status.getAttribute("role"), "status");
  assert.ok(root.querySelector(".runtime-toolbar").contains(status));
  assert.match(text(status), /Reading storage/);
  assert.equal(text(root.querySelector(".runtime-summary")), "");
  assert.ok(!isOff(root.querySelector("[data-runtime-act]")));
  assert.ok(!isOff(root.querySelector("[data-runtime-menu]")));
  assert.ok(isOff(root.querySelector("[data-runtime-refresh]")));
  release();
  holdStorage = null;
  await flush();
  assert.equal(text(status), "");
  assert.match(text(root), /Images: 9 kB/);
  assert.ok(!isOff(root.querySelector("[data-runtime-refresh]")));
  close();
});

test("refreshing storage from a playground keeps the existing summary and rows in place", async () => {
  await show([{ ...privateRow, playground: "local/a" }], "local/a");
  const row = root.querySelector("[data-runtime-row]");
  const summary = text(root.querySelector(".runtime-summary"));
  const status = root.querySelector(".runtime-refresh-status");
  const refresh = root.querySelector("[data-runtime-refresh]");
  let release;
  holdStorage = new Promise((resolve) => { release = resolve; });
  try {
    refresh.click();
    await flush();
    assert.match(text(status), /Reading storage/);
    assert.equal(text(root.querySelector(".runtime-summary")), summary);
    assert.equal(root.querySelector("[data-runtime-row]"), row);
    assert.ok(isOff(refresh));
  } finally {
    release();
    holdStorage = null;
    await flush();
    close();
  }
});


test("a playground lists only its named children and offers Create sandbox rather than mode settings", async () => {
  const { runtimesPage } = await import("../../../web/js/pages/runtimes.js");
  assert.equal(runtimesPage.title, "Sandboxes");
  assert.ok(runtimesPage.pattern.test("#/sandboxes"));
  assert.ok(runtimesPage.pattern.test("#/runtimes"), "existing bookmarks still open sandbox management");
  await show([{ ...privateRow, id: "runtime-demo", playground: "local/a", name: "Demo" },
    { ...privateRow, id: "runtime-other", playground: "local/b", name: "Not here" }], "local/a");
  assert.match(text(root), /Demo/);
  assert.doesNotMatch(text(root), /Not here|Runtime settings/);
  assert.ok(root.querySelector("[data-runtime-create]"));
  assert.equal(calls[0].path, "/api/runtimes?playground=local%2Fa");
  close();
});


test("the More popup follows jobs only while open and reopening targets the chosen source", async () => {
  const { runtimeManagerEntry } = await import("../../../web/js/dialogs/runtime-manager.js");
  await show([{ ...privateRow, playground: "local/a" }]);
  close();
  calls.length = 0;
  runtimeManagerEntry(store.item("playground", "local/a")).onSelect();
  await flush();
  const dialog = page.doc.querySelector(".runtime-dialog");
  assert.ok(dialog.open);
  assert.equal(runtimeManagerEntry(store.item("playground", "local/a")).label, "Sandboxes");
  assert.match(text(dialog.querySelector("h2")), /Private A/);
  assert.equal(calls[0].path, "/api/runtimes?playground=local%2Fa");
  assert.equal(posts().length, 0, "opening the inventory changes no runtime");
  const before = calls.length;
  store.state.job = { ...job, done: true };
  store.notify();
  await flush();
  assert.ok(calls.length > before, "a completed job updates the open inventory");
  dialog.querySelector("[data-close]").click();
  const after = calls.length;
  store.state.job = { ...job, id: "another", done: true };
  store.notify();
  await flush();
  assert.equal(calls.length, after, "closed popups do not refresh storage");
  store.state.playgrounds.push({ id: "local/b", name: "Source B", runtime: { mode: "shared" } });
  payload.runtimes = [{ ...privateRow, name: "Only B", playground: "local/b" }];
  runtimeManagerEntry(store.item("playground", "local/b")).onSelect();
  await flush();
  assert.match(text(dialog), /Source B/);
  assert.match(text(dialog), /Only B/);
  assert.deepEqual(calls.slice(-2).map(({ path }) => path),
    ["/api/runtimes?playground=local%2Fb", "/api/runtimes?playground=local%2Fb&storage=1"]);
  dialog.querySelector("[data-runtime-menu]").click();
  const escape = new Ev("keydown", { key: "Escape", cancelable: true });
  page.doc.dispatchEvent(escape);
  assert.ok(escape.defaultPrevented, "Escape does not also trigger the browser's modal cancellation");
  assert.ok(dialog.open);
  assert.ok(page.ids.menu.hidden);
  location.hash = "#/playgrounds/local/b";
  dialog.querySelector("[data-runtime-menu]").click();
  const source = page.ids.menu.querySelectorAll(".menu-item").find((el) => text(el).startsWith("Source playground"));
  page.doc.dispatchEvent(new Ev("click", { target: source }));
  await flush();
  assert.ok(!dialog.open, "the inventory closes even when the source page is already open");
  assert.equal(location.hash, "#/playgrounds/local/b");
});

test("Restart targets only the selected running runtime", async () => {
  await show([{ ...privateRow, running: 1 }]);
  await menu("Restart");
  mock.timers.tick(600);
  await flush();
  assert.deepEqual(posts().map(({ path, body }) => [path, body]), [["/api/runtimes/local/a/restart", {}]]);
  close();
});
