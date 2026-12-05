/**
 * Backend HTTP API client for Classroom Slide Explainer.
 * Works in browser extension contexts and Node.js unit tests (via injectable fetch).
 */

export const DEFAULT_BACKEND_URL = "http://localhost:8000";

export class ApiError extends Error {
  constructor(message, status = 500) {
    super(message);
    this.name = "ApiError";
    this.status = status;
  }
}

function normalizeBaseUrl(baseUrl) {
  return (baseUrl || DEFAULT_BACKEND_URL).replace(/\/+$/, "");
}

async function parseJsonSafe(resp) {
  const text = await resp.text();
  if (!text) return {};
  try {
    return JSON.parse(text);
  } catch {
    return { detail: text };
  }
}

async function requestJson(url, options = {}, fetchImpl = fetch) {
  let resp;
  try {
    resp = await fetchImpl(url, options);
  } catch (err) {
    throw new ApiError(
      `Cannot reach backend server (${err?.message || "network error"}). Ensure FastAPI is running.`,
      0
    );
  }

  const data = await parseJsonSafe(resp);
  if (!resp.ok) {
    throw new ApiError(data?.detail || `Request failed with HTTP ${resp.status}`, resp.status);
  }
  return data;
}

export async function checkHealth(baseUrl = DEFAULT_BACKEND_URL, fetchImpl = fetch) {
  return requestJson(`${normalizeBaseUrl(baseUrl)}/health`, { method: "GET" }, fetchImpl);
}

export async function lookupStudyGuide(baseUrl, token, fileId, fetchImpl = fetch) {
  return requestJson(
    `${normalizeBaseUrl(baseUrl)}/api/v1/study-guides/lookup`,
    {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Authorization: `Bearer ${token}`,
      },
      body: JSON.stringify({ file_id: fileId }),
    },
    fetchImpl
  );
}

export async function generateStudyGuideAsync(baseUrl, token, fileId, fetchImpl = fetch) {
  return requestJson(
    `${normalizeBaseUrl(baseUrl)}/api/v1/study-guides/generate-async`,
    {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Authorization: `Bearer ${token}`,
      },
      body: JSON.stringify({ file_id: fileId }),
    },
    fetchImpl
  );
}

export async function getJobStatus(baseUrl, jobId, fetchImpl = fetch) {
  return requestJson(
    `${normalizeBaseUrl(baseUrl)}/api/v1/study-guides/jobs/${encodeURIComponent(jobId)}`,
    { method: "GET" },
    fetchImpl
  );
}

export async function generateStudyGuideSync(baseUrl, token, fileId, fetchImpl = fetch) {
  return requestJson(
    `${normalizeBaseUrl(baseUrl)}/api/v1/study-guides/generate`,
    {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Authorization: `Bearer ${token}`,
      },
      body: JSON.stringify({ file_id: fileId }),
    },
    fetchImpl
  );
}

export async function listHistory(baseUrl, token, search = "", fetchImpl = fetch) {
  const query = search ? `?search=${encodeURIComponent(search)}` : "";
  return requestJson(
    `${normalizeBaseUrl(baseUrl)}/api/v1/study-guides/history${query}`,
    {
      method: "GET",
      headers: {
        Authorization: `Bearer ${token}`,
      },
    },
    fetchImpl
  );
}

/**
 * Execute an authenticated API operation and refresh the OAuth token once if 401 is returned.
 */
export async function withTokenRefresh(getToken, refreshToken, fn) {
  const token = await getToken();
  try {
    return await fn(token);
  } catch (err) {
    if (err?.status === 401 && typeof refreshToken === "function") {
      const freshToken = await refreshToken(token);
      return await fn(freshToken);
    }
    throw err;
  }
}
