// Self-check for the extension's security invariants.
//   node extension/test_security.js
// Two halves: the service worker run in a VM against a stub chrome and a stub
// fetch, and static checks on the manifest and the ports, where the point is
// that a capability is absent from the source rather than merely unreached.
const fs = require("fs");
const vm = require("vm");
const path = require("path");
const assert = require("assert");

const ROOT = path.join(__dirname, "..");
const read = (f) => fs.readFileSync(path.join(__dirname, f), "utf8");

// ── The service worker, in a box ────────────────────────────────────────────
// `reply` decides what JobBot answers for a given URL, so a test can make the
// token route work and the ingest route 401, and see what the worker does.
function worker({ enabled = true, state = {}, reply } = {}) {
  const fetches = [];
  const store = { enabled, ...state };
  let onMessage = null;
  const lifecycle = [];

  const sandbox = {
    console,
    fetch: (url, opts) => {
      fetches.push({ url, opts });
      return Promise.resolve(reply(url, opts));
    },
    chrome: {
      runtime: {
        id: "jobbot-extension-id",
        onMessage: { addListener: (cb) => (onMessage = cb) },
        onStartup: { addListener: (cb) => lifecycle.push(cb) },
        onInstalled: { addListener: (cb) => lifecycle.push(cb) },
      },
      storage: {
        local: {
          get: async (want) => {
            if (typeof want === "string")
              return store[want] === undefined ? {} : { [want]: store[want] };
            const out = { ...want };
            for (const k of Object.keys(want)) if (store[k] !== undefined) out[k] = store[k];
            return out;
          },
          set: async (obj) => Object.assign(store, obj),
        },
      },
    },
  };

  vm.runInNewContext(read("background.js"), sandbox);

  return {
    fetches,
    store,
    // A top-level function declaration lands on the sandbox global, which is
    // how the allowlist can be exercised directly rather than only through
    // the two URLs the worker happens to use.
    guardedFetch: sandbox.guardedFetch,
    // One delivery, resolved when the worker answers. `from` defaults to this
    // extension; pass something else to model a page trying to reach in.
    send(jobs, from = "jobbot-extension-id") {
      return new Promise((resolve) => {
        const kept = onMessage({ type: "jobs", jobs }, { id: from }, resolve);
        if (!kept) resolve(null);   // listener declined the message outright
      });
    },
    restart() { lifecycle.forEach((cb) => cb()); return this; },
    posted: () => fetches.filter((f) => f.opts?.method === "POST"),
  };
}

const ok = (data) => ({ ok: true, status: 200, json: async () => data });
const status = (code) => ({ ok: false, status: code, json: async () => ({ error: code }) });
const SAVED = { saved: 1, skipped: 0, received: 1, total: 42 };

const JOB = { url: "https://www.linkedin.com/jobs/view/111/", title: "Mech Co-op",
              company: "AMD", location: "Markham, ON", description: "Design cooling systems.",
              applicant_count: 31, easy_apply: false, apply_url: "https://careers.amd.com/x" };

const reply = (url) => (url.endsWith("/token") ? ok({ token: "tok-abc" }) : ok(SAVED));

async function testTokenBootstrapAndReuse() {
  const w = worker({ reply });
  const res = await w.send([JOB]);
  assert.strictEqual(res.ok, true, "delivery failed");

  assert.strictEqual(w.fetches.length, 2, "expected a token fetch then a POST");
  assert.ok(w.fetches[0].url.endsWith("/api/ingest/token"), "the token is fetched first");
  assert.strictEqual(w.fetches[0].opts.method, undefined, "the token fetch is a plain GET");
  const post = w.fetches[1];
  assert.strictEqual(post.opts.headers["X-JobBot-Token"], "tok-abc", "the token is not sent");
  assert.strictEqual(post.opts.headers["Content-Type"], "application/json",
    "JSON content type is what forces a cross-site caller into a preflight");

  await w.send([JOB]);
  assert.strictEqual(w.fetches.filter((f) => f.url.endsWith("/token")).length, 1,
    "the token is re-fetched on every delivery instead of being held");
  console.log("  ok  the token bootstraps once and is reused");
}

async function testTokenRefreshOn401() {
  let tokens = 0;
  let firstPost = true;
  const w = worker({
    reply: (url) => {
      if (url.endsWith("/token")) return ok({ token: "tok-" + ++tokens });
      if (firstPost) { firstPost = false; return status(401); }   // JobBot restarted
      return ok(SAVED);
    },
  });
  const res = await w.send([JOB]);
  assert.strictEqual(res.ok, true, "a rotated token was not recovered from");
  assert.strictEqual(tokens, 2, "the stale token was not discarded and re-fetched");
  assert.strictEqual(w.posted()[1].opts.headers["X-JobBot-Token"], "tok-2",
    "the retry reused the rejected token");

  // A 401 that survives the refresh is a failure, not an endless retry loop.
  const dead = worker({ reply: (url) => (url.endsWith("/token") ? ok({ token: "t" }) : status(401)) });
  const bad = await dead.send([JOB]);
  assert.strictEqual(bad.ok, false, "a permanently rejected token reported success");
  assert.strictEqual(dead.store.failures, 1, "the failure was not counted for the popup");
  assert.ok(dead.store.lastError, "no error was recorded for the popup");
  console.log("  ok  a rotated token is refreshed once, a rejected one is a counted failure");
}

async function testCaptureOffSendsNothing() {
  const w = worker({ enabled: false, reply });
  const res = await w.send([JOB]);
  assert.strictEqual(res.ok, false);
  assert.strictEqual(w.fetches.length, 0,
    "the worker delivered jobs while capture was switched off");
  console.log("  ok  with capture off the worker makes no request at all");
}

async function testOnlyJobFieldsAreTransmitted() {
  // A content script that had somehow scraped more than job text must not be
  // able to ship it: the worker rebuilds every payload from a fixed list.
  const w = worker({ reply });
  await w.send([{
    ...JOB,
    li_at: "AQEDATEIQ-session-cookie",
    csrfToken: "ajax:1234567890",
    localStorageDump: { credentials: "x" },
    cookies: "JSESSIONID=abc",
  }]);
  const sent = JSON.parse(w.posted()[0].opts.body);
  assert.deepStrictEqual(Object.keys(sent), ["jobs"]);
  assert.deepStrictEqual(Object.keys(sent.jobs[0]).sort(),
    ["applicant_count", "apply_url", "company", "description",
     "easy_apply", "location", "title", "url"],
    "something other than job text reached the wire");
  assert.ok(!w.posted()[0].opts.body.includes("AQEDATE"), "a session cookie was transmitted");
  assert.ok(!w.posted()[0].opts.body.includes("JSESSIONID"), "a session cookie was transmitted");
  console.log("  ok  only the eight job fields are ever transmitted");
}

// The manifest's /api/ingest/* path is not a boundary — Chrome grants host
// permissions per origin — so the boundary has to be here, and has to hold
// for a URL the worker was never meant to build.
async function testOutboundAllowlist() {
  const w = worker({ reply });
  const forbidden = [
    "http://127.0.0.1:5000/admin",
    "http://127.0.0.1:5000/jobs",
    "http://127.0.0.1:5000/demo/seed",
    "http://127.0.0.1:5000/api/ingest/",
    "http://127.0.0.1:5000/api/ingest/linkedin?x=1",     // exact match, not prefix
    "http://127.0.0.1:5000/api/ingest/linkedin/../../admin",
    "http://127.0.0.1:5001/api/ingest/linkedin",         // another port on this box
    "http://localhost:5000/api/ingest/linkedin",         // another spelling of loopback
    "https://www.linkedin.com/jobs/view/111/",
    "http://169.254.169.254/latest/meta-data/",
  ];
  for (const url of forbidden)
    assert.throws(() => w.guardedFetch(url), /refusing to fetch/, `${url} was allowed`);
  assert.strictEqual(w.fetches.length, 0, "a refused URL still reached fetch");

  for (const url of ["http://127.0.0.1:5000/api/ingest/token",
                     "http://127.0.0.1:5000/api/ingest/linkedin"])
    w.guardedFetch(url, { method: "POST" });
  assert.strictEqual(w.fetches.length, 2, "the two real routes were refused");
  console.log(`  ok  ${forbidden.length} other URLs are refused by the worker, the two ingest routes are not`);
}

// A redirect off these two routes means something other than JobBot is
// answering, and following it would carry the token there.
async function testRedirectsAreNotFollowed() {
  const w = worker({ reply });
  await w.send([JOB]);
  for (const f of w.fetches)
    assert.strictEqual(f.opts.redirect, "error",
      `${f.url} follows redirects, which can leave the origin`);
  console.log("  ok  neither request follows a redirect");
}

async function testEveryDestinationIsLoopback() {
  const w = worker({ reply });
  await w.send([JOB]);
  for (const f of w.fetches) {
    assert.ok(f.url.startsWith("http://127.0.0.1:5000/api/ingest/"),
      `the worker talked to ${f.url}`);
    assert.ok(!/linkedin\.com/i.test(f.url), "the extension made a request to LinkedIn");
  }
  console.log("  ok  every request goes to the local JobBot ingest endpoint and nowhere else");
}

async function testForeignSenderIgnored() {
  const w = worker({ reply });
  await w.send([JOB], "some-other-extension");
  assert.strictEqual(w.fetches.length, 0, "a message from another sender was acted on");
  console.log("  ok  a delivery request from anything but this extension is ignored");
}

async function testRestartTurnsCaptureOff() {
  const w = worker({ enabled: true, reply });
  w.restart();
  assert.strictEqual(w.store.enabled, false,
    "capture survived a browser restart instead of defaulting off");
  console.log("  ok  a browser or extension restart switches capture back off");
}

async function testFailuresResetOnSuccess() {
  const w = worker({ state: { failures: 3 }, reply });
  await w.send([JOB]);
  assert.strictEqual(w.store.failures, 0, "the failure count was not cleared by a success");
  assert.strictEqual(w.store.lastError, null);
  assert.strictEqual(w.store.sent, 1, "the delivered count was not advanced");
  console.log("  ok  a success clears the failure count the popup shows");
}

// ── Static: the manifest, the ports, the bind address ───────────────────────
function testManifestPermissionsAreMinimal() {
  const m = JSON.parse(read("manifest.json"));

  assert.deepStrictEqual(m.permissions, ["storage"],
    "storage holds the switch and the counters; nothing else is needed");
  // Each of these would grant reach the capture path has no use for, and
  // several would put LinkedIn credentials or LinkedIn traffic in range.
  for (const banned of ["cookies", "webRequest", "webRequestBlocking", "debugger",
                        "tabs", "scripting", "history", "downloads", "proxy",
                        "privacy", "management", "declarativeNetRequest",
                        "browsingData", "identity", "<all_urls>"])
    assert.ok(!(m.permissions || []).includes(banned) && !(m.optional_permissions || []).includes(banned),
      `manifest requests ${banned}`);

  // The narrowest pattern Chrome accepts, but only the *origin* part of it is
  // enforced — host permissions are origin-granular, so the path here records
  // intent. What actually confines the worker is ALLOWED in background.js,
  // which testOutboundAllowlist covers.
  assert.deepStrictEqual(m.host_permissions, ["http://127.0.0.1:5000/api/ingest/*"],
    "granted origin must be loopback on the configured port, nothing wider");
  assert.ok(!m.externally_connectable, "a page could message the worker directly");
  assert.ok(!m.web_accessible_resources, "extension files were exposed to pages");

  assert.strictEqual(m.content_scripts.length, 1);
  assert.deepStrictEqual(m.content_scripts[0].matches, ["https://www.linkedin.com/*"],
    "the content script must run on LinkedIn over https and nowhere else");
  assert.deepStrictEqual(m.content_scripts[0].js, ["linkedin.js"]);
  console.log("  ok  manifest asks for storage, one loopback path and one content script");
}

function testPortsAgreeAcrossTheStack() {
  const m = JSON.parse(read("manifest.json"));
  const manifestPort = m.host_permissions[0].match(/127\.0\.0\.1:(\d+)/)[1];
  const workerPorts = [...read("background.js").matchAll(/http:\/\/127\.0\.0\.1:(\d+)/g)]
    .map((x) => x[1]);
  assert.ok(workerPorts.length > 0, "the worker has no loopback endpoint");
  for (const p of workerPorts)
    assert.strictEqual(p, manifestPort, "the worker talks to a port the manifest does not allow");

  const cfgPath = path.join(ROOT, "config.json");
  const cfg = fs.existsSync(cfgPath) ? JSON.parse(fs.readFileSync(cfgPath, "utf8")) : {};
  const server = cfg.server ?? {};
  // Match app.py's defaults when a setting is absent.
  assert.strictEqual(String(Number(server.port ?? 5000)), manifestPort,
    "the extension is pointed at a port Flask is not configured to serve");
  assert.strictEqual(server.host ?? "127.0.0.1", "127.0.0.1", "Flask is configured off loopback");
  console.log(`  ok  manifest, worker and Flask config all agree on 127.0.0.1:${manifestPort}`);
}

function testFlaskBindsLoopbackOnly() {
  // Comments stripped: the file says "never 0.0.0.0" in prose, and prose is
  // not what binds a socket.
  const app = fs.readFileSync(path.join(ROOT, "app.py"), "utf8")
    .split("\n").filter((l) => !l.trim().startsWith("#")).join("\n");
  assert.ok(!app.includes("0.0.0.0"), "app.py can bind to every interface");
  assert.ok(/refusing to bind JobBot/.test(app),
    "app.py does not refuse a non-loopback host");
  assert.ok(/app\.run\([^)]*host=host/.test(app), "app.run does not pin its host");
  console.log("  ok  Flask refuses to start on anything but loopback");
}

function testNoLinkedInNetworkTargets() {
  // Anywhere in the extension. The content script's only linkedin.com strings
  // are the job URLs it builds for JobBot's own database, never fetched here.
  for (const f of ["background.js", "popup.js", "manifest.json"])
    assert.ok(!/linkedin\.com/i.test(read(f).replace(/https:\/\/www\.linkedin\.com\/\*/g, "")),
      `${f} names LinkedIn outside the content-script match pattern`);
  // Calls, not prose: linkedin.js discusses the pane's own fetch in comments.
  const li = read("linkedin.js");
  for (const re of [/\bfetch\s*\(/, /XMLHttpRequest/, /sendBeacon/])
    assert.ok(!re.test(li), "the content script can reach LinkedIn as your logged-in session");
  console.log("  ok  nothing in the extension can address LinkedIn over the network");
}

(async () => {
  await testTokenBootstrapAndReuse();
  await testTokenRefreshOn401();
  await testCaptureOffSendsNothing();
  await testOnlyJobFieldsAreTransmitted();
  await testOutboundAllowlist();
  await testRedirectsAreNotFollowed();
  await testEveryDestinationIsLoopback();
  await testForeignSenderIgnored();
  await testRestartTurnsCaptureOff();
  await testFailuresResetOnSuccess();
  testManifestPermissionsAreMinimal();
  testPortsAgreeAcrossTheStack();
  testFlaskBindsLoopbackOnly();
  testNoLinkedInNetworkTargets();
  console.log("extension security ok");
})();
