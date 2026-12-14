// Runs inside a platform UI that the Lab UI shows in a frame (x-ui-frames in docker-compose.yml). It tells the page that holds the
// UI which address it is on, so that Reload loads the page the person is on, not the one the UI started at: a page cannot read the
// address of a page served on another port, it can only be told it.
(function () {
  const parent = globalThis.parent;
  if (parent === globalThis.self) return;
  const labOrigins = ["http://localhost:9000", "http://127.0.0.1:9000"];
  function tell() {
    // The browser delivers only to the matching Lab origin, even when the parent sends no referrer.
    for (const origin of labOrigins) {
      parent.postMessage({ type: "gravitee-lab:location", url: location.href }, origin);
    }
  }
  ["pushState", "replaceState"].forEach(function (method) {
    const original = history[method];
    history[method] = function () {
      const result = original.apply(this, arguments);
      tell();
      return result;
    };
  });
  addEventListener("popstate", tell);
  addEventListener("hashchange", tell);
  tell();
})();
