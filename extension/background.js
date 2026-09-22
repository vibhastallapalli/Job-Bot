// Content scripts can't do cross-origin fetch under MV3 — the POST has to
// happen here, where host_permissions apply and there is no CORS preflight.
const ENDPOINT = "http://127.0.0.1:5000/api/ingest/linkedin";

chrome.runtime.onMessage.addListener((msg, _sender, respond) => {
  if (msg?.type !== "jobs" || !msg.jobs?.length) return;

  fetch(ENDPOINT, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ jobs: msg.jobs }),
  })
    .then((r) => (r.ok ? r.json() : Promise.reject(new Error("HTTP " + r.status))))
    .then(async (data) => {
      const { sent = 0 } = await chrome.storage.local.get("sent");
      await chrome.storage.local.set({
        sent: sent + (data.saved || 0),
        total: data.total,
        lastError: null,
        lastAt: Date.now(),
      });
      respond({ ok: true, ...data });
    })
    .catch(async (err) => {
      await chrome.storage.local.set({ lastError: String(err.message || err) });
      respond({ ok: false, error: String(err) });
    });

  return true; // keep the message channel open for the async respond
});
