const box = document.getElementById("enabled");

chrome.storage.local.get({ enabled: true, sent: 0, total: "—", lastError: null }, (s) => {
  box.checked = s.enabled;
  document.getElementById("sent").textContent = s.sent;
  document.getElementById("total").textContent = s.total ?? "—";
  document.getElementById("err").textContent = s.lastError
    ? "Last error: " + s.lastError + " (is JobBot running on :5000?)"
    : "";
});

box.addEventListener("change", () => chrome.storage.local.set({ enabled: box.checked }));
