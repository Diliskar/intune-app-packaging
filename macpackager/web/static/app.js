// App shell: platform tabs, Microsoft sign-in, job console (live log + progress).
// Platform modules (platform/macos.js, later platform/windows.js) register their own
// Alpine components and use the shared stores below.
"use strict";

const fmt = {
  bytes(n) {
    if (n == null) return "";
    const units = ["B", "KB", "MB", "GB", "TB"];
    let i = 0;
    while (n >= 1024 && i < units.length - 1) { n /= 1024; i++; }
    return i === 0 ? `${n} B` : `${n.toFixed(1)} ${units[i]}`;
  },
  date(ts) {
    if (!ts) return "";
    const d = typeof ts === "number" ? new Date(ts * 1000) : new Date(ts);
    return d.toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
  },
  ago(ts) {
    if (!ts) return "";
    const d = typeof ts === "number" ? ts * 1000 : Date.parse(ts);
    const s = Math.round((Date.now() - d) / 1000);
    if (s < 60) return "just now";
    if (s < 3600) return `${Math.floor(s / 60)} min ago`;
    if (s < 86400) return `${Math.floor(s / 3600)} h ago`;
    return fmt.date(ts);
  },
  duration(sec) {
    if (sec == null || !isFinite(sec)) return "";
    sec = Math.max(0, Math.round(sec));
    const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60;
    return h ? `${h}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}` : `${m}:${String(s).padStart(2, "0")}`;
  },
  pct(done, total) { return total ? Math.min(100, Math.round((100 * done) / total)) : 0; },
};

// Must match API_VERSION in web/api_common.py (see there).
const EXPECTED_API_VERSION = 14;

// Tiny event bus so platform modules can react to finished jobs / sign-in changes.
const bus = new EventTarget();
const emit = (name, detail) => bus.dispatchEvent(new CustomEvent(name, { detail }));

document.addEventListener("alpine:init", () => {
  // -- connection to the macpackager server -----------------------------------------
  // offline: it doesn't answer; asked again every few seconds, and "server-back" is emitted
  // when it does. locked: it answers, but it was restarted, so this page (and its session
  // token) belongs to the earlier run: only the new link from the terminal helps.
  Alpine.store("conn", {
    offline: false,
    locked: false,
    _timer: null,
    lost() {
      if (this.offline || this.locked) return;
      this.offline = true;
      this._timer = setInterval(() => this.probe(), 3000);
    },
    probe() { return api.get("/api/info").catch(() => {}); },   // its outcome arrives through the hooks
    back() {
      if (!this.offline) return;
      this.offline = false;
      clearInterval(this._timer);
      emit("server-back");
    },
    lock() {
      this.locked = true;
      this.offline = false;
      clearInterval(this._timer);
    },
  });
  api.hooks.offline = () => Alpine.store("conn").lost();
  api.hooks.online = () => Alpine.store("conn").back();
  api.hooks.locked = () => Alpine.store("conn").lock();
  api.hooks.signedOut = () => Alpine.store("auth").expired();

  // -- sign-in -------------------------------------------------------------------
  Alpine.store("auth", {
    loaded: false,
    configured: true,
    signedIn: false,
    account: null,
    error: null,
    busy: false,

    async refresh() {
      try {
        const st = await api.get("/api/auth/status");
        const was = this.signedIn;
        Object.assign(this, { loaded: true, configured: st.configured, signedIn: !!st.signed_in,
                              account: st.account, error: st.error || null });
        if (st.signin_job) Alpine.store("console").follow({ id: st.signin_job, kind: "signin", title: "Sign in to Microsoft" });
        if (was !== this.signedIn) emit("auth-changed", this.signedIn);
      } catch (e) {
        this.error = e.message;
      }
    },
    // method: "browser" | "device_code" for this sign-in only (replaces one that is waiting);
    // omitted: the method chosen in Settings.
    async signIn(method) {
      this.busy = true;
      try {
        const job = await api.post("/api/auth/signin", method ? { method } : undefined);
        Alpine.store("console").follow(job);
      } catch (e) {
        Alpine.store("toast").error(e.message);
      } finally {
        this.busy = false;
      }
    },
    async cancelSignIn() {
      try {
        await api.post("/api/auth/cancel");
      } catch (e) {
        Alpine.store("toast").error(e.message);
      }
    },
    async signOut() {
      await api.post("/api/auth/signout");
      await this.refresh();
    },
    // A request was refused as "not signed in" although the page still shows an account:
    // the Microsoft session ended (refresh token expired or revoked). Say so once.
    async expired() {
      if (!this.signedIn || this._checking) return;
      this._checking = true;
      try {
        await this.refresh();
        if (!this.signedIn) Alpine.store("toast").show("Your Microsoft session has expired: sign in again.", "warn", 9000);
      } finally {
        this._checking = false;
      }
    },
  });

  // -- notifications ---------------------------------------------------------------
  Alpine.store("toast", {
    items: [],
    show(message, kind = "info", ms = 5000) {
      const item = { id: Math.random(), message, kind };
      this.items.push(item);
      if (ms) setTimeout(() => this.dismiss(item.id), ms);
    },
    error(message) { this.show(message, "err", 9000); },
    dismiss(id) { this.items = this.items.filter((i) => i.id !== id); },
  });

  // -- file picker (browses the Mac running the server: home folder and /Volumes) -----
  // const path = await Alpine.store("picker").open({ title, accept: "installer" | "file" | "image" | "any" | "folder" })
  // accept "folder": files are shown dimmed and "Choose this folder" returns the folder being shown.
  Alpine.store("picker", {
    visible: false,
    title: "",
    accept: "any",
    path: "",
    parent: null,
    entries: [],
    error: null,
    showHidden: false,
    _resolve: null,

    open({ title = "Choose a file", accept = "any", start = null } = {}) {
      Object.assign(this, { visible: true, title, accept, error: null, entries: [] });
      this.load(start).then(() => { if (start && this.error) this.load(null); });   // start folder gone: the default
      return new Promise((resolve) => { this._resolve = resolve; });
    },
    async load(path) {
      try {
        const q = new URLSearchParams();
        if (path) q.set("path", path);
        if (this.showHidden) q.set("show_hidden", "true");
        const r = await api.get(`/api/fs/browse?${q}`);
        Object.assign(this, { path: r.path, parent: r.parent, entries: r.entries, error: null });
      } catch (e) {
        this.error = e.message;
      }
    },
    selectable(e) {
      if (e.type === "dir" || this.accept === "folder") return false;
      if (this.accept === "installer") return e.type === "installer";
      if (this.accept === "image") return /\.(png|jpe?g)$/i.test(e.name);
      if (this.accept === "file") return e.type === "file";
      return true;
    },
    click(e) {
      if (e.type === "dir") return this.load(e.path);
      if (this.selectable(e)) this.choose(e.path);
    },
    choose(path) {
      this.visible = false;
      if (this._resolve) this._resolve(path);
      this._resolve = null;
    },
    cancel() { this.choose(null); },
  });

  // -- global settings (projects folder, signing defaults, identifier prefix, Intune connection) --
  Alpine.store("settings", {
    visible: false,
    data: null,
    form: null,
    saving: false,
    // Platform modules add a function that returns true while they hold unsaved changes;
    // switching the projects folder asks before discarding them.
    unsavedGuards: [],
    // The projects folder follows the setting unless --projects-dir or MACPKG_PROJECTS_DIR chose it.
    get projectsLocked() { return !!this.data && ["flag", "env"].includes(this.data.projects_dir.source); },
    async chooseProjectsDir() {
      const p = this.data.projects_dir;
      const path = await Alpine.store("picker").open({
        title: "Choose the projects folder", accept: "folder",
        start: this.form.projects_dir || (p.exists ? p.path : null) });
      if (path) this.form.projects_dir = path;
    },
    // Intune values set by an environment variable can't be changed here (the variable wins).
    fromEnv(key) { return !!this.data && key in this.data.intune.env; },
    editable(key) { return !this.fromEnv(key) && !(key === "sign_in" && this.data?.intune.app_only); },
    async open() {
      this.visible = true;
      try {
        this.data = await api.get("/api/settings");
        const intune = this.data.intune;
        // Values overridden by the environment are shown (read-only) instead of the stored ones.
        this.form = { projects_dir: this.data.projects_dir.stored || "",
                      identifier_prefix: this.data.identifier_prefix || "",
                      identity: this.data.signing.identity || "", sign_by_default: this.data.signing.sign_by_default,
                      tenant_id: intune.env.tenant_id || intune.tenant_id || "",
                      client_id: intune.env.client_id || intune.client_id || "",
                      sign_in: intune.env.sign_in || intune.sign_in };
      } catch (e) {
        Alpine.store("toast").error(e.message);
      }
    },
    async save() {
      this.saving = true;
      try {
        // Keep the stored value of anything the environment overrides (its field is read-only).
        const stored = this.data.intune;
        const projectsBefore = this.data.projects_dir;
        const body = {};
        if (!this.projectsLocked) {
          body.projects_dir = this.form.projects_dir.trim();
          if (body.projects_dir !== (projectsBefore.stored || "") && this.unsavedGuards.some((dirty) => dirty()) &&
              !confirm("Switching the projects folder discards your unsaved changes. Continue?")) return;
        }
        this.data = await api.put("/api/settings", {
          ...body,
          identifier_prefix: this.form.identifier_prefix,
          signing: { identity: this.form.identity || null, sign_by_default: this.form.sign_by_default },
          intune: {
            tenant_id: this.fromEnv("tenant_id") ? stored.tenant_id : this.form.tenant_id,
            client_id: this.fromEnv("client_id") ? stored.client_id : this.form.client_id,
            sign_in: this.fromEnv("sign_in") ? stored.sign_in : this.form.sign_in,
          },
        });
        this.visible = false;
        Alpine.store("toast").show("Settings saved", "ok");
        if (this.data.projects_dir.path !== projectsBefore.path) emit("projects-dir-changed", this.data.projects_dir.path);
        await Alpine.store("auth").refresh();   // the Intune connection may have changed
      } catch (e) {
        Alpine.store("toast").error(e.message);
      } finally {
        this.saving = false;
      }
    },
  });

  // -- job console ------------------------------------------------------------------
  Alpine.store("console", {
    job: null,           // {id, title, kind, project, status, error, result}
    lines: [],           // {ts, text, level}
    tasks: [],           // progress bars: {stage, done, total, started, finished}
    stages: [],          // workflow steps: {name, status, message}
    deviceCode: null,    // device code sign-in waiting: {user_code, verification_uri, deadline, ...}
    browserSignin: null, // browser sign-in waiting: {timeout, redirect_uri, deadline}
    now: Date.now() / 1000,   // ticks every second (app shell), for the sign-in countdown
    reconnecting: false, // the event stream was interrupted and the browser is reconnecting
    recent: [],
    _es: null,
    maxLines: 3000,

    follow(job) {
      if (this.job && this.job.id === job.id && this._es) return;
      if (this._es) this._es.close();
      Object.assign(this, { job: { ...job }, lines: [], tasks: [], stages: [], deviceCode: null, browserSignin: null,
                            reconnecting: false });
      this._es = api.followJob(job.id, {
        log: (e) => this._line(e.message, e.level, e.ts),
        progress: (e) => this._progress(e),
        stage: (e) => this._stage(e),
        status: (e) => this._status(e),
        cancelling: () => { this.job.cancelling = true; this._line("cancelling…", "muted"); },
        cancellable: (e) => { this.job.cancellable = e.value; },
        device_code: (e) => { this.deviceCode = { ...e, deadline: e.expires_in ? e.ts + e.expires_in : null }; this.browserSignin = null; },
        browser_signin: (e) => { this.browserSignin = { ...e, deadline: e.timeout ? e.ts + e.timeout : null }; this.deviceCode = null; },
        signin_end: () => {
          this.deviceCode = null;
          this.browserSignin = null;
          // A build or publish that had to sign in again: the top bar should know (a sign-in
          // job reports at its end instead, when the token is stored).
          if (this.job && this.job.kind !== "signin") Alpine.store("auth").refresh();
        },
        open: () => { this.reconnecting = false; this._refollowed = 0; },
        error: (closed) => {
          if (closed) { this._streamLost(); return; }
          this.reconnecting = true;
          if (!Alpine.store("conn").offline) Alpine.store("conn").probe();   // "no connection" banner if the server is gone
        },
        build_result: (e) => this._line(`built ${e.pkg} (${fmt.bytes(e.size)})${e.passthrough ? ", vendor pkg passed through" : ""}`),
        end: () => {
          this._es = null;
          this.deviceCode = null;
          this.browserSignin = null;
          this.loadRecent();
          emit("job-finished", this.job);
          if (this.job.kind === "signin") Alpine.store("auth").refresh();
        },
      });
    },
    // The event stream ended without the job's "end". Ask what became of the job, so the page
    // doesn't wait forever for a job the server no longer has.
    async _streamLost() {
      const job = this.job;
      this._es = null;
      this.reconnecting = false;
      this.deviceCode = null;
      this.browserSignin = null;
      if (!job) return;
      let summary = null;
      try {
        summary = await api.get(`/api/jobs/${encodeURIComponent(job.id)}`);
      } catch (e) {
        if (e.code === "offline") {          // not even reachable: look again when it is
          this.reconnecting = true;
          this._resync = job.id;
          return;
        }
      }
      if (this.job !== job) return;          // the user moved on to another job meanwhile
      if (summary) {
        // Still known: replay it from the start. Not endlessly, if the stream fails every time.
        this._refollowed = (this._refollowed || 0) + 1;
        if (this._refollowed <= 3) return this.follow(summary);
        job.error = "the live log of this job can't be read";
        this._line("The live log of this job keeps failing. Reload the page to see how the job ended.", "error");
      } else {
        job.error = "the server was restarted while this job was running";
        this._line("The server no longer knows this job: it was restarted while the job was running.", "error");
        this._line("Check the project (and the app in Intune) before you run it again.", "error");
      }
      job.status = "lost";
      emit("job-finished", job);
    },
    resync() {
      if (!this._resync || !this.job || this.job.id !== this._resync) return;
      this._resync = null;
      this._streamLost();
    },
    // What the sign-in banner says when a job other than "Sign in" asks for a sign-in.
    get signinReason() {
      const j = this.job;
      if (!j || j.kind === "signin" || !(this.deviceCode || this.browserSignin)) return "";
      return `Your Microsoft session has expired. “${j.title}” is waiting and continues as soon as you have signed in again.`;
    },
    get signinLeft() {
      const s = this.deviceCode || this.browserSignin;
      if (!s || !s.deadline) return "";
      const left = s.deadline - this.now;
      return left > 0 ? `${fmt.duration(left)} left` : "time is up";
    },
    _line(text, level = "info", ts = Date.now() / 1000) {
      for (const part of String(text ?? "").replace(/\n$/, "").split("\n")) {
        this.lines.push({ ts, text: part, level });
      }
      if (this.lines.length > this.maxLines) this.lines.splice(0, this.lines.length - this.maxLines);
    },
    _progress(e) {
      let t = this.tasks.find((x) => x.stage === e.stage && !x.finished);
      if (!t) {
        this.tasks.push({ stage: e.stage, done: 0, total: e.total, started: e.ts, finished: false, rate: 0 });
        t = this.tasks[this.tasks.length - 1];  // the reactive copy, so updates render
      }
      t.done = e.done;
      t.total = e.total;
      const elapsed = Math.max(e.ts - t.started, 0.001);
      t.rate = t.done / elapsed;
      if (t.done >= t.total) { t.finished = true; t.elapsed = elapsed; }
    },
    _stage(e) {
      const s = this.stages.find((x) => x.name === e.stage);
      if (s) Object.assign(s, { status: e.status, message: e.message });
      else this.stages.push({ name: e.stage, status: e.status, message: e.message });
    },
    _status(e) {
      if (!this.job) return;
      this.job.status = e.status;
      if (e.error) { this.job.error = e.error; this._line(`error: ${e.error}`, "error", e.ts); }
      if (e.result) this.job.result = e.result;
      if (e.status === "running") this._line(`▶ ${this.job.title}`, "muted", e.ts);
      if (e.status === "cancelled") this._line("■ cancelled", "muted", e.ts);
      if (e.status === "succeeded") this._line("✓ done", "ok", e.ts);
      if (e.status === "failed" && this.job.kind !== "signin") Alpine.store("toast").error(`${this.job.title} failed: ${e.error}`);
    },
    eta(t) { return t.rate > 0 && !t.finished ? fmt.duration((t.total - t.done) / t.rate) : ""; },
    get running() { return this.job && (this.job.status === "running" || this.job.status === "queued"); },
    // A build can be stopped at any time, a publish until it starts to change Intune.
    get canCancel() { return !!(this.running && this.job.cancellable); },
    async cancel() {
      const job = this.job;
      if (!this.canCancel || job.cancelling) return;
      job.cancelling = true;
      try {
        await api.post(`/api/jobs/${encodeURIComponent(job.id)}/cancel`);
      } catch (e) {
        job.cancelling = false;
        // Too late: the log shows how the job goes on or ended.
        Alpine.store("toast").show(`Not cancelled: ${e.message}`, "warn");
      }
    },
    async loadRecent() {
      try { this.recent = (await api.get("/api/jobs")).slice(0, 15); } catch { /* ignore */ }
    },
    async resumeActive() {
      await this.loadRecent();
      const active = this.recent.find((j) => j.status === "running" || j.status === "queued");
      if (active) this.follow(active);
    },
    copyCode() {
      if (this.deviceCode) navigator.clipboard.writeText(this.deviceCode.user_code);
      Alpine.store("toast").show("Code copied");
    },
  });
});

// Root component: info + platform tabs.
function appShell() {
  return {
    info: null,
    outdated: false,
    platform: "macos",
    async loadInfo() {
      try {
        this.info = await api.get("/api/info");
        this.outdated = this.info.api_version !== EXPECTED_API_VERSION;
      } catch (e) {
        Alpine.store("toast").error(e.message);
      }
    },
    async init() {
      await this.loadInfo();
      bus.addEventListener("projects-dir-changed", () => this.loadInfo());
      // The server answers again after an interruption: it may be a newer one (version check),
      // the sign-in may have changed, and a job may have finished unseen.
      bus.addEventListener("server-back", () => {
        this.loadInfo();
        Alpine.store("auth").refresh();
        Alpine.store("console").resync();
      });
      setInterval(() => { Alpine.store("console").now = Date.now() / 1000; }, 1000);
      try {
        const saved = localStorage.getItem("macpkg.platform");
        if (saved && this.info?.platforms.some((p) => p.id === saved)) this.platform = saved;
      } catch { /* storage unavailable */ }
      // A file dropped outside a drop zone would make the browser navigate away from the app.
      window.addEventListener("dragover", (ev) => ev.preventDefault());
      window.addEventListener("drop", (ev) => {
        ev.preventDefault();
        if (ev.dataTransfer?.files?.length) Alpine.store("toast").show("Drop files onto the payload area (Edit → 2 Payload).");
      });
      await Alpine.store("auth").refresh();
      await Alpine.store("console").resumeActive();
      setInterval(() => Alpine.store("auth").refresh(), 5 * 60 * 1000);
    },
    select(id) {
      this.platform = id;
      try { localStorage.setItem("macpkg.platform", id); } catch { /* ignore */ }
    },
  };
}

// Job console component (log auto-scroll).
function jobConsole() {
  return {
    follow: true,
    init() {
      this.$watch("$store.console.lines.length", () => this.$nextTick(() => {
        if (this.follow) this.$refs.log.scrollTop = this.$refs.log.scrollHeight;
      }));
    },
    onScroll() {
      const el = this.$refs.log;
      this.follow = el.scrollHeight - el.scrollTop - el.clientHeight < 24;
    },
  };
}
