/**
 * MV3 background service worker.
 * Handles Google OAuth tokens (chrome.identity) and background job polling so
 * study guide generation survives popup close/reopen.
 */

import {
  DEFAULT_BACKEND_URL,
  checkHealth,
  generateStudyGuideAsync,
  getJobStatus,
  listHistory,
  lookupStudyGuide,
  withTokenRefresh,
} from "./src/api_client.js";

const STORAGE_BACKEND_URL = "backendUrl";
const STORAGE_ACTIVE_JOB = "activeJob";

async function getBackendUrl() {
  const data = await chrome.storage.sync.get({ [STORAGE_BACKEND_URL]: DEFAULT_BACKEND_URL });
  return data[STORAGE_BACKEND_URL] || DEFAULT_BACKEND_URL;
}

function getAuthToken(interactive = false) {
  return new Promise((resolve, reject) => {
    chrome.identity.getAuthToken({ interactive }, (token) => {
      if (chrome.runtime.lastError) {
        reject(new Error(chrome.runtime.lastError.message));
        return;
      }
      if (!token) {
        reject(new Error("Google sign-in is required."));
        return;
      }
      resolve(token);
    });
  });
}

function removeCachedToken(token) {
  return new Promise((resolve) => {
    if (!token) {
      resolve();
      return;
    }
    chrome.identity.removeCachedAuthToken({ token }, () => resolve());
  });
}

async function refreshInteractiveToken(oldToken) {
  await removeCachedToken(oldToken);
  return getAuthToken(true);
}

async function setActiveJob(jobState) {
  await chrome.storage.local.set({ [STORAGE_ACTIVE_JOB]: jobState });
}

async function updateBadge(text, color) {
  try {
    await chrome.action.setBadgeText({ text });
    if (color) {
      await chrome.action.setBadgeBackgroundColor({ color });
    }
  } catch {
    // Ignore badge errors in headless/test environments
  }
}

async function pollJobUntilDone(baseUrl, jobId, fileId, title) {
  await updateBadge("...", "#2563EB");

  for (let i = 0; i < 240; i++) {
    await new Promise((r) => setTimeout(r, 1500));
    try {
      const status = await getJobStatus(baseUrl, jobId);
      const state = {
        jobId,
        fileId,
        title,
        status: status.status,
        stage: status.stage,
        progress: status.progress,
        result: status.result || null,
        error: status.error || null,
      };
      await setActiveJob(state);

      if (status.status === "completed") {
        await updateBadge("OK", "#059669");
        return state;
      }
      if (status.status === "failed") {
        await updateBadge("!", "#DC2626");
        return state;
      }
    } catch (err) {
      const failedState = {
        jobId,
        fileId,
        title,
        status: "failed",
        stage: "Connection lost",
        progress: 0,
        result: null,
        error: err.message,
      };
      await setActiveJob(failedState);
      await updateBadge("!", "#DC2626");
      return failedState;
    }
  }

  const timedOut = {
    jobId,
    fileId,
    title,
    status: "failed",
    stage: "Timed out",
    progress: 0,
    result: null,
    error: "Generation timed out while waiting for backend.",
  };
  await setActiveJob(timedOut);
  await updateBadge("!", "#DC2626");
  return timedOut;
}

chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
  (async () => {
    const baseUrl = await getBackendUrl();

    switch (message?.type) {
      case "CHECK_HEALTH": {
        const health = await checkHealth(baseUrl);
        sendResponse({ ok: true, health, baseUrl });
        break;
      }

      case "GET_AUTH_STATUS": {
        try {
          const token = await getAuthToken(Boolean(message.interactive));
          sendResponse({ ok: true, signedIn: Boolean(token) });
        } catch (err) {
          sendResponse({ ok: true, signedIn: false, error: err.message });
        }
        break;
      }

      case "SIGN_OUT": {
        try {
          const token = await getAuthToken(false);
          await removeCachedToken(token);
        } catch {
          // Ignore if no cached token
        }
        sendResponse({ ok: true });
        break;
      }

      case "LOOKUP_GUIDE": {
        const data = await withTokenRefresh(
          () => getAuthToken(Boolean(message.interactive)),
          refreshInteractiveToken,
          (token) => lookupStudyGuide(baseUrl, token, message.fileId)
        );
        sendResponse({ ok: true, data });
        break;
      }

      case "START_GENERATION": {
        const started = await withTokenRefresh(
          () => getAuthToken(true),
          refreshInteractiveToken,
          (token) => generateStudyGuideAsync(baseUrl, token, message.fileId)
        );
        const initialState = {
          jobId: started.job_id,
          fileId: message.fileId,
          title: message.title || "Lecture Slides",
          status: started.status,
          stage: "Starting pipeline...",
          progress: 5,
          result: null,
          error: null,
        };
        await setActiveJob(initialState);
        // Fire-and-forget background poller inside service worker
        pollJobUntilDone(baseUrl, started.job_id, message.fileId, initialState.title);
        sendResponse({ ok: true, job: initialState });
        break;
      }

      case "GET_ACTIVE_JOB": {
        const stored = await chrome.storage.local.get({ [STORAGE_ACTIVE_JOB]: null });
        let job = stored[STORAGE_ACTIVE_JOB];
        if (job && job.status === "running" && job.jobId) {
          try {
            const latest = await getJobStatus(baseUrl, job.jobId);
            job = { ...job, ...latest };
            await setActiveJob(job);
          } catch {
            // Return cached job if polling blip occurs
          }
        }
        sendResponse({ ok: true, job });
        break;
      }

      case "CLEAR_ACTIVE_JOB": {
        await chrome.storage.local.remove(STORAGE_ACTIVE_JOB);
        await updateBadge("", "#2563EB");
        sendResponse({ ok: true });
        break;
      }

      case "LIST_HISTORY": {
        const data = await withTokenRefresh(
          () => getAuthToken(Boolean(message.interactive)),
          refreshInteractiveToken,
          (token) => listHistory(baseUrl, token, message.search || "")
        );
        sendResponse({ ok: true, data });
        break;
      }

      default:
        sendResponse({ ok: false, error: `Unknown message type: ${message?.type}` });
    }
  })().catch((err) => {
    sendResponse({
      ok: false,
      error: err?.message || "Unexpected extension error",
      status: err?.status ?? 500,
    });
  });

  return true; // Keep message channel open for async response
});
