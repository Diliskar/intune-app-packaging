// Small API client shared by all pages/platform modules.
// - every request is same-origin and carries the session cookie automatically
// - state-changing requests add the X-Macpackager header (CSRF protection, see app.py)
// - api.hooks tell the app shell what every request learns about the server:
//     offline()    no answer at all (the server stopped, or the Mac is asleep)
//     online()     it answered (whatever the answer was)
//     locked()     it answered 401 session_locked: it was restarted, this page is from the earlier run
//     signedOut()  it answered 401 not_signed_in: the Microsoft session is gone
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

  const hooks = { offline: null, online: null, locked: null, signedOut: null };
  const tell = (name) => { if (hooks[name]) hooks[name](); };

  async function request(method, url, body) {
    const opts = { method, headers: {}, credentials: "same-origin" };
    if (method !== "GET") opts.headers["X-Macpackager"] = "1";
    if (body instanceof FormData) {
      opts.body = body;
    } else if (body !== undefined) {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(body);
    }
    let resp, text;
    try {
      resp = await fetch(url, opts);
      text = await resp.text();
    } catch {
      tell("offline");
      throw new ApiError(0, { detail: "no connection to the macpackager server", code: "offline" });
    }
    let data = null;
    try { data = text ? JSON.parse(text) : null; } catch { data = { detail: text }; }
    // A restarted server answers, but not to this page: that is "locked", not "back".
    const locked = resp.status === 401 && data && data.code === "session_locked";
    tell(locked ? "locked" : "online");
    if (!resp.ok) {
      if (resp.status === 401 && data && data.code === "not_signed_in") tell("signedOut");
      throw new ApiError(resp.status, data);
    }
    return data;
  }

  // Follow a job's server-sent events. handlers: {log, progress, stage, status, device_code, browser_signin, signin_end, end, ...}
  // Returns the EventSource; it reconnects (and resumes via Last-Event-ID) on its own. Two handlers
  // are about the stream itself, not the job:
  //   open()          connected, also again after an interruption
  //   error(closed)   interrupted. closed = false: the browser is reconnecting. closed = true: it gave
  //                   up, because the server answered with an error (restarted: the job is unknown).
  function followJob(jobId, handlers) {
    const es = new EventSource(`/api/jobs/${encodeURIComponent(jobId)}/events`);
    for (const kind of Object.keys(handlers)) {
      if (kind === "end" || kind === "open" || kind === "error") continue;
      es.addEventListener(kind, (ev) => handlers[kind](JSON.parse(ev.data)));
    }
    es.addEventListener("end", () => { es.close(); handlers.end && handlers.end(); });
    es.onopen = () => { handlers.open && handlers.open(); };
    es.onerror = () => {
      const closed = es.readyState === 2;
      if (closed) es.close();
      handlers.error && handlers.error(closed);
    };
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
      xhr.onerror = () => {
        tell("offline");
        reject(new ApiError(0, { detail: "upload failed: no connection to the macpackager server", code: "offline" }));
      };
      const form = new FormData();
      form.append("file", file, file.name);
      xhr.send(form);
    });
  }

  return {
    ApiError,
    hooks,
    upload,
    get: (url) => request("GET", url),
    post: (url, body) => request("POST", url, body),
    put: (url, body) => request("PUT", url, body),
    del: (url) => request("DELETE", url),
    followJob,
  };
})();
