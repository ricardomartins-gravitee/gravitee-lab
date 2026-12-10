// Run the injected script as its console page runs it.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { runInNewContext } from "node:vm";

const filename = fileURLToPath(new URL("../../../frames/location.js", import.meta.url));
const script = readFileSync(filename, "utf8");
const origins = ["http://localhost:9000", "http://127.0.0.1:9000"];

test("a frame reports its address only to the Lab's two loopback origins", () => {
  const sent = [];
  const events = {};
  const location = { href: "http://localhost:8084/first" };
  const history = { pushState() { return "pushed"; }, replaceState() {} };
  const window = { parent: { postMessage(data, origin) { sent.push([data.type, data.url, origin]); } } };
  runInNewContext(script, { window, location, history, addEventListener(name, callback) { events[name] = callback; } }, { filename });
  const messages = url => origins.map(origin => ["gravitee-lab:location", url, origin]);

  assert.deepEqual(sent.splice(0), messages(location.href));

  location.href = "http://localhost:8084/next#tab";
  assert.equal(history.pushState(), "pushed");
  assert.deepEqual(sent.splice(0), messages(location.href));
  history.replaceState();
  assert.deepEqual(sent.splice(0), messages(location.href));
  for (const event of ["popstate", "hashchange"]) {
    events[event]();
    assert.deepEqual(sent.splice(0), messages(location.href));
  }
});

test("a standalone console does not install location reporting", () => {
  const window = {};
  window.parent = window;
  runInNewContext(script, { window }, { filename });
});
