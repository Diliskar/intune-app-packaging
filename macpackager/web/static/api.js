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

  // Follow a job's server-sent events. handlers: {log, progress, stage, status, device_code, browser_signin, signin_end, end, ...}
  // Returns the EventSource; it reconnects (and resumes via Last-Event-ID) on its own.
  function followJob(jobId, handlers) {
    const es = new EventSource(`/api/jobs/${encodeURIComponent(jobId)}/events`);
    for (const kind of Object.keys(handlers)) {
      if (kind === "end") continue;
      es.addEventListener(kind, (ev) => handlers[kind](JSON.parse(ev.data)));
    }
    es.addEventListener("end", () => { es.close(); handlers.end && handlers.end(); });
    return es;
  }

  // Upload one file with progress (fetch has no upload progress). Resolves with the JSON body.
  function upload(url, file, onProgress) {
    return new Promise((resolve, reject) => {
      const xhr = new XMLHttpRequest();
      xhr.open("POST", url);
      xhr.setRequestHeader("X-Macpackager", "1");
      xhr.responseType = "text";
      if (onProgress) xhr.upload.onprogress = (e) => e.lengthComputable && onProgress(e.loaded, e.total);
      xhr.onload = () => {
        let data = null;
        try { data = xhr.responseText ? JSON.parse(xhr.responseText) : null; } catch { data = { detail: xhr.responseText }; }
        if (xhr.status >= 200 && xhr.status < 300) resolve(data);
        else reject(new ApiError(xhr.status, data));
      };
      xhr.onerror = () => reject(new ApiError(0, { detail: "upload failed (network error)" }));
      const form = new FormData();
      form.append("file", file, file.name);
      xhr.send(form);
    });
  }

  return {
    ApiError,
    upload,
    get: (url) => request("GET", url),
    post: (url, body) => request("POST", url, body),
    put: (url, body) => request("PUT", url, body),
    del: (url) => request("DELETE", url),
    followJob,
  };
})();
