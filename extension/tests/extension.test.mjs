import assert from "node:assert/strict";
import { describe, it } from "node:test";

import {
  ApiError,
  checkHealth,
  generateStudyGuideAsync,
  getJobStatus,
  listHistory,
  lookupStudyGuide,
  withTokenRefresh,
} from "../src/api_client.js";
import {
  detectSourceType,
  extractDriveFileId,
  scanClassroomLinks,
} from "../src/url_parser.js";

describe("url_parser", () => {
  it("extracts file IDs from Drive, Slides, and raw IDs", () => {
    assert.equal(
      extractDriveFileId("https://drive.google.com/file/d/1AbCdEfGhIjKlMnOpQrStUvWx/view?usp=sharing"),
      "1AbCdEfGhIjKlMnOpQrStUvWx"
    );
    assert.equal(
      extractDriveFileId("https://drive.google.com/u/1/open?id=1AbCdEfGhIjKlMnOpQrStUvWx"),
      "1AbCdEfGhIjKlMnOpQrStUvWx"
    );
    assert.equal(
      extractDriveFileId("https://docs.google.com/presentation/d/1SlideDeckId1234567890/edit#slide=id.p"),
      "1SlideDeckId1234567890"
    );
    assert.equal(extractDriveFileId("1RawFileId1234567890"), "1RawFileId1234567890");
  });

  it("ignores Google Docs URLs and empty/invalid inputs", () => {
    assert.equal(
      extractDriveFileId("https://docs.google.com/document/d/1DocId1234567890123/edit"),
      null
    );
    assert.equal(extractDriveFileId("https://example.com/foo.pdf"), null);
    assert.equal(extractDriveFileId(""), null);
  });

  it("classifies source types accurately", () => {
    assert.equal(
      detectSourceType("https://docs.google.com/presentation/d/1SlideDeckId1234567890/edit"),
      "slides"
    );
    assert.equal(
      detectSourceType("https://drive.google.com/file/d/1AbCdEfGhIjKlMnOpQrStUvWx/view"),
      "drive_pdf"
    );
    assert.equal(detectSourceType("https://classroom.google.com/c/123/m/456/details"), "classroom");
  });

  it("deduplicates Classroom attachment links", () => {
    const found = scanClassroomLinks([
      { href: "https://drive.google.com/file/d/1PdfFileId1234567890/view", text: "Lecture 1 PDF" },
      { href: "https://drive.google.com/open?id=1PdfFileId1234567890", text: "Duplicate" },
      { href: "https://docs.google.com/presentation/d/1SlidesId1234567890/edit", text: "" },
    ]);
    assert.equal(found.length, 2);
    assert.equal(found[0].title, "Lecture 1 PDF");
    assert.equal(found[1].title, "Google Slides Deck");
  });
});

describe("api_client", () => {
  it("calls health, lookup, async generate, job status, and history endpoints", async () => {
    const calls = [];
    const mockFetch = async (url, opts) => {
      calls.push({ url, opts });
      if (url.endsWith("/health")) {
        return new Response(JSON.stringify({ status: "ok", primary_model: "gemini/flash" }), { status: 200 });
      }
      if (url.endsWith("/lookup")) {
        return new Response(JSON.stringify({ found: false }), { status: 200 });
      }
      if (url.endsWith("/generate-async")) {
        return new Response(JSON.stringify({ job_id: "job-1", status: "running" }), { status: 200 });
      }
      if (url.endsWith("/jobs/job-1")) {
        return new Response(JSON.stringify({ job_id: "job-1", status: "completed", progress: 100 }), { status: 200 });
      }
      if (url.includes("/history")) {
        return new Response(JSON.stringify({ guides: [], count: 0 }), { status: 200 });
      }
      return new Response("not found", { status: 404 });
    };

    const h = await checkHealth("http://localhost:8000/", mockFetch);
    assert.equal(h.status, "ok");

    const l = await lookupStudyGuide("http://localhost:8000", "tok", "file-1", mockFetch);
    assert.equal(l.found, false);

    const g = await generateStudyGuideAsync("http://localhost:8000", "tok", "file-1", mockFetch);
    assert.equal(g.job_id, "job-1");

    const j = await getJobStatus("http://localhost:8000", "job-1", mockFetch);
    assert.equal(j.progress, 100);

    const hist = await listHistory("http://localhost:8000", "tok", "physics", mockFetch);
    assert.equal(hist.count, 0);
    assert.ok(calls.some((c) => c.url.endsWith("/history?search=physics")));
  });

  it("refreshes OAuth token once on 401", async () => {
    let attempts = 0;
    const result = await withTokenRefresh(
      async () => "stale-token",
      async () => "fresh-token",
      async (token) => {
        attempts += 1;
        if (token === "stale-token") {
          throw new ApiError("expired", 401);
        }
        return `ok-with-${token}`;
      }
    );
    assert.equal(attempts, 2);
    assert.equal(result, "ok-with-fresh-token");
  });
});
