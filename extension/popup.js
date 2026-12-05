import { detectSourceType, extractDriveFileId } from "./src/url_parser.js";

const el = (id) => document.getElementById(id);

let currentItem = null;
let pollTimer = null;
let searchTimer = null;

function sendBg(message) {
  return new Promise((resolve) => {
    chrome.runtime.sendMessage(message, (resp) => {
      if (chrome.runtime.lastError) {
        resolve({ ok: false, error: chrome.runtime.lastError.message });
        return;
      }
      resolve(resp || { ok: false, error: "No response from extension service worker." });
    });
  });
}

function showAlert(msg) {
  if (!msg) {
    el("alert-box").classList.add("hidden");
    return;
  }
  el("alert-text").textContent = msg;
  el("alert-box").classList.remove("hidden");
}

function hideAllStates() {
  for (const id of ["state-existing", "state-new", "state-running", "state-complete"]) {
    el(id).classList.add("hidden");
  }
}

function setActionState(stateName) {
  el("action-card").classList.remove("hidden");
  hideAllStates();
  el(`state-${stateName}`).classList.remove("hidden");
}

async function refreshHealth() {
  const res = await sendBg({ type: "CHECK_HEALTH" });
  const dot = el("health-dot");
  const label = el("health-label");
  dot.classList.remove("status-checking", "status-online", "status-offline");

  if (res.ok && res.health?.status === "ok") {
    dot.classList.add("status-online");
    label.textContent = `Backend ready (${res.health.primary_model.split("/").pop()})`;
  } else {
    dot.classList.add("status-offline");
    label.textContent = "Backend offline — start FastAPI on :8000";
  }
}

async function ensureAuth(interactive = false) {
  const res = await sendBg({ type: "GET_AUTH_STATUS", interactive });
  if (res.signedIn) {
    el("auth-card").classList.add("hidden");
    return true;
  }
  el("auth-card").classList.remove("hidden");
  return false;
}

function renderDetectedItem(item) {
  currentItem = item;
  const badge = el("source-badge");
  badge.classList.remove("badge-neutral", "badge-info");

  if (!item) {
    badge.classList.add("badge-neutral");
    badge.textContent = "No deck detected";
    el("detected-title").textContent = "Open a Google Drive PDF, Google Slides, or Classroom assignment.";
    el("detected-id").textContent = "";
    el("action-card").classList.add("hidden");
    return;
  }

  badge.classList.add("badge-info");
  badge.textContent = item.sourceType === "slides" ? "Google Slides" : "Drive PDF";
  el("detected-title").textContent = item.title || "Lecture Slides";
  el("detected-id").textContent = `ID: ${item.fileId}`;
}

async function runLookup(item) {
  if (!item) return;
  showAlert("");
  const signedIn = await ensureAuth(false);
  if (!signedIn) {
    el("action-card").classList.add("hidden");
    return;
  }

  const res = await sendBg({ type: "LOOKUP_GUIDE", fileId: item.fileId, interactive: false });
  if (!res.ok) {
    showAlert(res.error);
    setActionState("new");
    return;
  }

  if (res.data?.found) {
    el("existing-title").textContent = res.data.title || "Study Guide";
    el("open-existing-link").href = res.data.doc_url;
    setActionState("existing");
  } else {
    setActionState("new");
  }
}

async function detectActiveTabSlides() {
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  if (!tab?.id) {
    renderDetectedItem(null);
    return;
  }

  // Try asking the content script first (supports Classroom multi-attachment scanning)
  let detected = null;
  try {
    detected = await chrome.tabs.sendMessage(tab.id, { type: "GET_DETECTED_SLIDES" });
  } catch {
    // Content script may not run on non-matching tabs; fallback to URL parsing
  }

  let items = detected?.items || [];
  if (items.length === 0 && tab.url) {
    const fileId = extractDriveFileId(tab.url);
    if (fileId) {
      items = [
        {
          fileId,
          title: (tab.title || "").replace(/ - Google (Drive|Slides)$/, "").trim() || "Lecture Slides",
          sourceType: detectSourceType(tab.url),
          url: tab.url,
        },
      ];
    }
  }

  const selectWrap = el("multi-select-wrap");
  const select = el("slide-select");
  if (items.length > 1) {
    select.innerHTML = "";
    for (const item of items) {
      const opt = document.createElement("option");
      opt.value = item.fileId;
      opt.textContent = item.title;
      select.appendChild(opt);
    }
    select.onchange = () => {
      const picked = items.find((i) => i.fileId === select.value);
      renderDetectedItem(picked);
      runLookup(picked);
    };
    selectWrap.classList.remove("hidden");
  } else {
    selectWrap.classList.add("hidden");
  }

  renderDetectedItem(items[0] || null);
  if (items[0]) {
    await runLookup(items[0]);
  }
}

function renderActiveJob(job) {
  if (!job) return false;

  if (job.status === "running" || job.status === "queued") {
    setActionState("running");
    const pct = Math.max(0, Math.min(100, job.progress || 0));
    el("progress-stage").textContent = job.stage || "Processing...";
    el("progress-pct").textContent = `${pct}%`;
    el("progress-fill").style.width = `${pct}%`;
    el("progress-fill").parentElement.setAttribute("aria-valuenow", String(pct));
    return true;
  }

  if (job.status === "completed" && job.result) {
    setActionState("complete");
    const r = job.result;
    el("complete-summary").textContent = `${r.message} (${r.slide_count || 0} slides processed)`;
    const partsWrap = el("parts-list");
    partsWrap.innerHTML = "";

    const parts = r.parts?.length
      ? r.parts
      : [{ doc_url: r.doc_url, title: r.title || "Open Study Guide" }];

    for (const part of parts) {
      const link = document.createElement("a");
      link.className = "btn btn-success";
      link.href = part.doc_url;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      link.textContent = parts.length > 1 ? `Open ${part.title}` : "Open Study Guide in Google Docs";
      partsWrap.appendChild(link);
    }
    return false;
  }

  if (job.status === "failed") {
    showAlert(job.error || "Study guide generation failed.");
    setActionState("new");
    return false;
  }

  return false;
}

function startJobPolling() {
  if (pollTimer) clearInterval(pollTimer);
  pollTimer = setInterval(async () => {
    const res = await sendBg({ type: "GET_ACTIVE_JOB" });
    if (!res.ok || !res.job) {
      clearInterval(pollTimer);
      pollTimer = null;
      return;
    }
    const stillRunning = renderActiveJob(res.job);
    if (!stillRunning) {
      clearInterval(pollTimer);
      pollTimer = null;
    }
  }, 1000);
}

async function loadHistory(search = "") {
  const container = el("history-list");
  container.innerHTML = '<p class="empty-msg">Loading study guides...</p>';

  const res = await sendBg({ type: "LIST_HISTORY", search, interactive: true });
  if (!res.ok) {
    container.innerHTML = `<p class="empty-msg">${res.error}</p>`;
    return;
  }

  const guides = res.data?.guides || [];
  if (guides.length === 0) {
    container.innerHTML = '<p class="empty-msg">No study guides found yet.</p>';
    return;
  }

  container.innerHTML = "";
  for (const g of guides) {
    const a = document.createElement("a");
    a.className = "history-item";
    a.href = g.doc_url;
    a.target = "_blank";
    a.rel = "noopener noreferrer";

    const title = document.createElement("span");
    title.className = "history-title";
    title.textContent = g.title;

    const meta = document.createElement("span");
    meta.className = "history-meta";
    meta.textContent = g.created_time ? new Date(g.created_time).toLocaleDateString() : "Google Doc";

    a.append(title, meta);
    container.appendChild(a);
  }
}

function switchTab(tabName) {
  const isExplain = tabName === "explain";
  el("tab-explain").classList.toggle("active", isExplain);
  el("tab-history").classList.toggle("active", !isExplain);
  el("tab-explain").setAttribute("aria-selected", String(isExplain));
  el("tab-history").setAttribute("aria-selected", String(!isExplain));
  el("panel-explain").classList.toggle("hidden", !isExplain);
  el("panel-history").classList.toggle("hidden", isExplain);

  if (!isExplain) {
    loadHistory(el("history-search").value.trim());
  }
}

// Event bindings
el("tab-explain").addEventListener("click", () => switchTab("explain"));
el("tab-history").addEventListener("click", () => switchTab("history"));
el("open-options-btn").addEventListener("click", () => chrome.runtime.openOptionsPage());

el("signin-btn").addEventListener("click", async () => {
  showAlert("");
  const ok = await ensureAuth(true);
  if (ok && currentItem) {
    await runLookup(currentItem);
  }
});

el("manual-apply-btn").addEventListener("click", async () => {
  const raw = el("manual-input").value.trim();
  const fileId = extractDriveFileId(raw);
  if (!fileId) {
    showAlert("Please paste a valid Google Drive PDF URL, Google Slides URL, or Drive File ID.");
    return;
  }
  const item = {
    fileId,
    title: "Manual Lecture File",
    sourceType: detectSourceType(raw),
    url: raw,
  };
  renderDetectedItem(item);
  await runLookup(item);
});

el("generate-btn").addEventListener("click", async () => {
  if (!currentItem) return;
  showAlert("");
  el("generate-btn").disabled = true;

  const res = await sendBg({
    type: "START_GENERATION",
    fileId: currentItem.fileId,
    title: currentItem.title,
  });

  el("generate-btn").disabled = false;
  if (!res.ok) {
    showAlert(res.error);
    return;
  }

  renderActiveJob(res.job);
  startJobPolling();
});

el("reset-job-btn").addEventListener("click", async () => {
  await sendBg({ type: "CLEAR_ACTIVE_JOB" });
  if (currentItem) {
    await runLookup(currentItem);
  } else {
    el("action-card").classList.add("hidden");
  }
});

el("history-search").addEventListener("input", (e) => {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(() => loadHistory(e.target.value.trim()), 250);
});

// Initialize popup
(async function init() {
  await Promise.all([refreshHealth(), ensureAuth(false)]);
  const activeRes = await sendBg({ type: "GET_ACTIVE_JOB" });
  if (activeRes.ok && activeRes.job) {
    renderDetectedItem({
      fileId: activeRes.job.fileId,
      title: activeRes.job.title,
      sourceType: "drive_pdf",
    });
    const running = renderActiveJob(activeRes.job);
    if (running) {
      startJobPolling();
      return;
    }
    if (activeRes.job.status === "completed") {
      return;
    }
  }
  await detectActiveTabSlides();
})();
