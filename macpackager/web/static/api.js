// Small API client shared by all pages/platform modules.
// - every request is same-origin and carries the session cookie automatically
// - state-changing requests add the X-Macpackager header (CSRF protection, see app.py)
"use strict";

const api = (() => {
  class ApiError extends Error {
    constructor(status, body) {
      super((body && body.detail) || `HTTP ${status}`);
      this.status = status;
      this.code = body && body.code;
      this.body = body;
    }
  }

  async function request(method, url, body) {
    const opts = { method, headers: {}, credentials: "same-origin" };
    if (method !== "GET") opts.headers["X-Macpackager"] = "1";
    if (body instanceof FormData) {
      opts.body = body;
    } else if (body !== undefined) {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(body);
    }
    const resp = await fetch(url, opts);
    const text = await resp.text();
    let data = null;
    try { data = text ? JSON.parse(text) : null; } catch { data = { detail: text }; }
    if (!resp.ok) throw new ApiError(resp.status, data);
    return data;
  }

  // Follow a job's server-sent events. handlers: {log, progress, stage, status, device_code, end, ...}
  // Returns the EventSource; it reconnects (and resumes via Last-Event-ID) on its own.
  function followJob(jobId, handlers) {
    const es = new EventSource(`/api/jobs/${encodeURIComponent(jobId)}/events`);
    const kinds = ["log", "progress", "stage", "status", "device_code"];
    for (const kind of kinds) {
      es.addEventListener(kind, (ev) => handlers[kind] && handlers[kind](JSON.parse(ev.data)));
    }
    es.addEventListener("end", () => { es.close(); handlers.end && handlers.end(); });
    return es;
  }

  return {
    ApiError,
    get: (url) => request("GET", url),
    post: (url, body) => request("POST", url, body),
    put: (url, body) => request("PUT", url, body),
    del: (url) => request("DELETE", url),
    followJob,
  };
})();
