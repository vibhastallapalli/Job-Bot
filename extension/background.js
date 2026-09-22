// Content scripts can't do cross-origin fetch under MV3 — the POST has to
// happen here, where host_permissions apply and there is no CORS preflight.
//
// This file is the extension's only network code. It talks to exactly one
// origin, JobBot on loopback, and never to LinkedIn: nothing here fetches a
// job page, calls a LinkedIn API or touches a cookie. Everything sent was
// already rendered in a tab you opened yourself.
const ORIGIN = "http://127.0.0.1:5000";
const ENDPOINT = `${ORIGIN}/api/ingest/linkedin`;
const TOKEN_URL = `${ORIGIN}/api/ingest/token`;

// Chrome grants host permissions at origin granularity: the /api/ingest/*
// path in the manifest records intent, it does not enforce anything. Without
// this list a bug here could reach /admin, /jobs, another port, or the cloud
// metadata address, and carry the token there. So the allowlist lives in
// code, exact-match, and guardedFetch is the only network call in the file.
const ALLOWED = new Set([TOKEN_URL, ENDPOINT]);

// redirect: "error" rather than following one. JobBot never redirects these
// two routes, so a redirect means something else is answering — and following
// it would hand the token to whatever origin it pointed at.
function guardedFetch(url, init) {
  if (!ALLOWED.has(url)) throw new Error(`refusing to fetch ${url}`);
  return fetch(url, { ...init, redirect: "error" });
}

// Capture is off until you switch it on, and closing the browser switches it
// off again — an enable lasts one browsing session, never forever. The
// content script defaults to off too, so a worker that never woke up cannot
// leave capture running by omission.
const off = () => chrome.storage.local.set({ enabled: false });
chrome.runtime.onStartup.addListener(off);
chrome.runtime.onInstalled.addListener(off);

// Nothing leaves the browser but these eight fields. A content script is part
// of the same extension, so this is not a defence against a rewritten one —
// it is what makes "JobBot transmits job text and nothing else" a property
// you can check in one place instead of auditing every extractor.
const FIELDS = ["url", "title", "company", "location", "description",
                "applicant_count", "easy_apply", "apply_url"];
const only = (job) => Object.fromEntries(
  FIELDS.filter((k) => job?.[k] != null).map((k) => [k, job[k]]));

// JobBot answers this route without any CORS header, so a web page can send
// the request but can never read the reply, while this worker reads it fine.
// That asymmetry is what lets the token bootstrap itself with no copy-paste.
// Kept in memory only: it is JobBot's secret, not LinkedIn's, and it never
// reaches a page.
let token = null;

async function tokenised(body) {
  if (!token) {
    const r = await guardedFetch(TOKEN_URL);
    if (!r.ok) throw new Error(`HTTP ${r.status} fetching the JobBot token`);
    token = (await r.json()).token;
  }
  return guardedFetch(ENDPOINT, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-JobBot-Token": token },
    body,
  });
}

async function deliver(jobs) {
  // Second gate on the switch. The content script already checks, but it
  // lives in a page that may have been running since before you turned
  // capture off, so the delivery side refuses too.
  const { enabled } = await chrome.storage.local.get({ enabled: false });
  if (!enabled) return { ok: false, error: "capture is off" };

  const body = JSON.stringify({ jobs: jobs.map(only) });
  let r = await tokenised(body);
  if (r.status === 401) {   // JobBot restarted with a new token
    token = null;
    r = await tokenised(body);
  }
  if (!r.ok) throw new Error("HTTP " + r.status);

  const data = await r.json();
  const { sent = 0 } = await chrome.storage.local.get("sent");
  await chrome.storage.local.set({
    sent: sent + (data.saved || 0),
    total: data.total,
    failures: 0,
    lastError: null,
    lastAt: Date.now(),
  });
  return { ok: true, ...data };
}

chrome.runtime.onMessage.addListener((msg, sender, respond) => {
  // Only this extension's own content script may ask for a delivery. No
  // externally_connectable is declared either, so a page cannot reach here.
  if (sender.id !== chrome.runtime.id) return;
  if (msg?.type !== "jobs" || !Array.isArray(msg.jobs) || !msg.jobs.length) return;

  deliver(msg.jobs)
    .then(respond)
    .catch(async (err) => {
      const { failures = 0 } = await chrome.storage.local.get("failures");
      await chrome.storage.local.set({
        failures: failures + 1,
        lastError: String(err.message || err),
      });
      respond({ ok: false, error: String(err) });
    });

  return true; // keep the message channel open for the async respond
});
