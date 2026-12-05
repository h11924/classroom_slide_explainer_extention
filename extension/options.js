import { DEFAULT_BACKEND_URL, checkHealth } from "./src/api_client.js";

const urlInput = document.getElementById("backend-url");
const statusMsg = document.getElementById("status-msg");

async function loadSettings() {
  const data = await chrome.storage.sync.get({ backendUrl: DEFAULT_BACKEND_URL });
  urlInput.value = data.backendUrl || DEFAULT_BACKEND_URL;
}

document.getElementById("save-btn").addEventListener("click", async () => {
  const url = (urlInput.value.trim() || DEFAULT_BACKEND_URL).replace(/\/+$/, "");
  await chrome.storage.sync.set({ backendUrl: url });
  urlInput.value = url;

  statusMsg.textContent = "Testing connection...";
  try {
    const health = await checkHealth(url);
    statusMsg.style.color = "#059669";
    statusMsg.textContent = `Connected! Service: ${health.service} (${health.primary_model})`;
  } catch (err) {
    statusMsg.style.color = "#dc2626";
    statusMsg.textContent = `Saved, but server unreachable: ${err.message}`;
  }
});

document.getElementById("signout-btn").addEventListener("click", () => {
  chrome.runtime.sendMessage({ type: "SIGN_OUT" }, () => {
    statusMsg.style.color = "#0f172a";
    statusMsg.textContent = "Cleared cached Google OAuth token.";
  });
});

loadSettings();
