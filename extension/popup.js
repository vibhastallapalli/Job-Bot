const box = document.getElementById("enabled");
const set = (id, val) => (document.getElementById(id).textContent = val);

// Defaults mirror the content script's: off unless storage says otherwise, so
// a popup opened before anything has run never claims capture is on.
const DEFAULTS = { enabled: false, sent: 0, queued: 0, dropped: 0, failures: 0,
                   total: "—", lastError: null };

function render(s) {
  box.checked = s.enabled;
  const state = document.getElementById("state");
  state.textContent = s.enabled ? "ON — reading jobs you browse" : "OFF — nothing is read or sent";
  state.className = "state " + (s.enabled ? "on" : "off");

  set("sent", s.sent);
  set("total", s.total ?? "—");
  set("queued", s.queued);
  set("failed", s.failures);
  set("dropped", s.dropped);
  // The two counts that mean something is wrong stay out of the way until
  // they aren't zero.
  document.getElementById("failedLine").style.display = s.failures ? "" : "none";
  document.getElementById("droppedLine").style.display = s.dropped ? "" : "none";
  document.getElementById("err").textContent = s.lastError
    ? "Last error: " + s.lastError + " (is JobBot running on 127.0.0.1:5000?)"
    : "";
}

chrome.storage.local.get(DEFAULTS, render);
// The popup stays open while capture runs, so keep it live rather than
// showing a snapshot that is stale the moment a batch lands.
chrome.storage.onChanged.addListener(() => chrome.storage.local.get(DEFAULTS, render));

box.addEventListener("change", () => chrome.storage.local.set({ enabled: box.checked }));
