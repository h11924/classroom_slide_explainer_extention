/**
 * Content script injected on Google Classroom, Google Drive, and Google Slides.
 * Detects lecture PDFs / Slides in the active page and replies to popup queries.
 */

(() => {
  const DRIVE_FILE_D_RE = /drive\.google\.com\/(?:u\/\d+\/)?file\/d\/([a-zA-Z0-9_-]{10,})/;
  const SLIDES_D_RE = /docs\.google\.com\/(?:u\/\d+\/)?presentation\/d\/([a-zA-Z0-9_-]{10,})/;
  const DRIVE_ID_PARAM_RE = /[?&]id=([a-zA-Z0-9_-]{10,})/;

  function extractId(url) {
    if (!url) return null;
    if (/docs\.google\.com\/(?:u\/\d+\/)?document\/d\//.test(url)) return null;
    for (const re of [DRIVE_FILE_D_RE, SLIDES_D_RE]) {
      const m = url.match(re);
      if (m?.[1]) return m[1];
    }
    if (/drive\.google\.com|classroom\.google\.com/.test(url)) {
      const m = url.match(DRIVE_ID_PARAM_RE);
      if (m?.[1]) return m[1];
    }
    return null;
  }

  function classify(url) {
    if (SLIDES_D_RE.test(url)) return "slides";
    if (DRIVE_FILE_D_RE.test(url) || (/drive\.google\.com/.test(url) && DRIVE_ID_PARAM_RE.test(url))) {
      return "drive_pdf";
    }
    if (/classroom\.google\.com/.test(url)) return "classroom";
    return "unknown";
  }

  function detectOnCurrentPage() {
    const pageUrl = window.location.href;
    const directId = extractId(pageUrl);
    if (directId) {
      const cleanTitle = (document.title || "")
        .replace(/ - Google (Drive|Slides)$/, "")
        .trim();
      return {
        pageType: classify(pageUrl),
        items: [
          {
            fileId: directId,
            title: cleanTitle || "Current Lecture Slides",
            sourceType: classify(pageUrl),
            url: pageUrl,
          },
        ],
      };
    }

    // On Google Classroom, scan anchors & embedded Drive viewers
    const candidates = [];
    const seen = new Set();
    const nodes = document.querySelectorAll(
      'a[href*="drive.google.com"], a[href*="docs.google.com/presentation"], iframe[src*="drive.google.com"]'
    );

    for (const node of nodes) {
      const href = node.getAttribute("href") || node.getAttribute("src") || "";
      const fileId = extractId(href);
      if (!fileId || seen.has(fileId)) continue;
      seen.add(fileId);

      const label =
        (node.getAttribute("aria-label") || node.textContent || "")
          .replace(/\s+/g, " ")
          .trim() || "Classroom Attachment";

      candidates.push({
        fileId,
        title: label,
        sourceType: classify(href),
        url: href,
      });
    }

    return {
      pageType: classify(pageUrl),
      items: candidates,
    };
  }

  chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
    if (message?.type === "GET_DETECTED_SLIDES") {
      sendResponse(detectOnCurrentPage());
    }
  });
})();
