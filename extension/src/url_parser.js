/**
 * Pure URL & Google Drive file ID parsing helpers shared by content script,
 * popup UI, and unit tests.
 */

const DRIVE_FILE_D_RE = /drive\.google\.com\/(?:u\/\d+\/)?file\/d\/([a-zA-Z0-9_-]{10,})/;
const SLIDES_D_RE = /docs\.google\.com\/(?:u\/\d+\/)?presentation\/d\/([a-zA-Z0-9_-]{10,})/;
const DRIVE_ID_PARAM_RE = /[?&]id=([a-zA-Z0-9_-]{10,})/;
const RAW_FILE_ID_RE = /^[a-zA-Z0-9_-]{15,}$/;

/**
 * Extract a Google Drive file_id from a Drive/Slides/Classroom URL or raw ID.
 * Returns null if no valid ID is found.
 */
export function extractDriveFileId(input) {
  if (!input || typeof input !== "string") return null;
  const trimmed = input.trim();
  if (!trimmed) return null;

  if (RAW_FILE_ID_RE.test(trimmed)) {
    return trimmed;
  }

  // Ignore Google Docs URLs (so we don't treat an already-opened study guide as source PDF)
  if (/docs\.google\.com\/(?:u\/\d+\/)?document\/d\//.test(trimmed)) {
    return null;
  }

  for (const pattern of [DRIVE_FILE_D_RE, SLIDES_D_RE]) {
    const match = trimmed.match(pattern);
    if (match?.[1]) return match[1];
  }

  if (/drive\.google\.com/.test(trimmed) || /classroom\.google\.com/.test(trimmed)) {
    const paramMatch = trimmed.match(DRIVE_ID_PARAM_RE);
    if (paramMatch?.[1]) return paramMatch[1];
  }

  return null;
}

/**
 * Classify the active URL source type for display badges.
 */
export function detectSourceType(url) {
  if (!url || typeof url !== "string") return "unknown";
  if (SLIDES_D_RE.test(url)) return "slides";
  if (DRIVE_FILE_D_RE.test(url) || (/drive\.google\.com/.test(url) && DRIVE_ID_PARAM_RE.test(url))) {
    return "drive_pdf";
  }
  if (/classroom\.google\.com/.test(url)) return "classroom";
  return "unknown";
}

/**
 * Deduplicate and extract candidate lecture PDF/Slides links scanned from a
 * Google Classroom DOM (`[{ href, text }]`).
 */
export function scanClassroomLinks(anchors) {
  if (!Array.isArray(anchors)) return [];
  const seen = new Set();
  const items = [];

  for (const anchor of anchors) {
    const href = anchor?.href || "";
    const fileId = extractDriveFileId(href);
    if (!fileId || seen.has(fileId)) continue;
    seen.add(fileId);

    const rawTitle = (anchor?.text || "").replace(/\s+/g, " ").trim();
    const sourceType = detectSourceType(href);
    items.push({
      fileId,
      title: rawTitle || (sourceType === "slides" ? "Google Slides Deck" : "Lecture PDF"),
      sourceType,
      url: href,
    });
  }

  return items;
}
