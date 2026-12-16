// macOS platform: project list + project detail (read-only in M2) + Build / Publish.
"use strict";

const MACOS_STATUS = {
  new: { label: "Not published", cls: "" },
  published: { label: "Published", cls: "ok" },
  changed: { label: "Changed", cls: "warn" },
  error: { label: "Problem", cls: "err" },
};

function macosView() {
  return {
    projects: [],
    loading: true,
    selected: null,       // project name
    detail: null,
    detailError: null,
    intune: null,         // live app state from Intune
    intuneError: null,
    groupNames: {},
    script: null,         // {title, content} for the script viewer
    showYaml: false,
    sign: "default",      // default | on | off
    forceUpload: false,
    iconBust: Date.now(),

    async init() {
      await this.loadProjects();
      let saved = null;
      try { saved = localStorage.getItem("macpkg.macos.project"); } catch { /* ignore */ }
      const first = this.projects.find((p) => p.name === saved) || this.projects[0];
      if (first) await this.open(first.name);
      bus.addEventListener("job-finished", (ev) => this.onJobFinished(ev.detail));
      bus.addEventListener("auth-changed", () => this.loadLive());
      window.addEventListener("focus", () => this.loadProjects());
    },

    status(s) { return MACOS_STATUS[s] || { label: s, cls: "" }; },

    async loadProjects() {
      try {
        this.projects = await api.get("/api/macos/projects");
      } catch (e) {
        Alpine.store("toast").error(`Could not load projects: ${e.message}`);
      } finally {
        this.loading = false;
      }
    },

    async open(name) {
      this.selected = name;
      this.script = null;
      this.showYaml = false;
      this.forceUpload = false;
      this.sign = "default";
      try { localStorage.setItem("macpkg.macos.project", name); } catch { /* ignore */ }
      await this.loadDetail();
    },

    async loadDetail() {
      if (!this.selected) return;
      try {
        this.detail = await api.get(`/api/macos/projects/${encodeURIComponent(this.selected)}`);
        this.detailError = null;
        this.iconBust = Date.now();
      } catch (e) {
        this.detail = null;
        this.detailError = e.message;
      }
      this.loadLive();
    },

    // Intune state + group names: only when signed in (never triggers a sign-in).
    async loadLive() {
      this.intune = null;
      this.intuneError = null;
      const d = this.detail;
      if (!d || !Alpine.store("auth").signedIn) return;
      const ids = this.assignments.map((a) => a.group).filter((g) => /^[0-9a-f-]{36}$/i.test(g));
      if (ids.length) {
        api.post("/api/groups/names", { ids }).then((names) => { this.groupNames = { ...this.groupNames, ...names }; })
          .catch(() => {});
      }
      if (d.app_id) {
        const name = d.name;
        try {
          const app = await api.get(`/api/macos/projects/${encodeURIComponent(name)}/intune`);
          if (this.selected === name) this.intune = app;
        } catch (e) {
          if (this.selected === name) this.intuneError = e.message;
        }
      }
    },

    // -- derived ---------------------------------------------------------------------
    get recipe() { return this.detail?.recipe || {}; },
    get intuneCfg() { return this.recipe.intune || {}; },
    get assignments() { return this.intuneCfg.assignments || []; },
    get busy() { return !!this.detail?.active_job || this.consoleBusyHere; },
    get consoleBusyHere() {
      const c = Alpine.store("console");
      return c.running && c.job?.project === this.selected;
    },
    get passthrough() {
      const d = this.detail;
      return d && d.source?.kind === "pkg" && !d.files?.length && !d.scripts?.preinstall && !d.scripts?.postinstall;
    },
    get signingLabel() {
      const s = this.detail?.signing;
      if (!s) return "";
      if (s.error) return "misconfigured";
      return s.identity ? `signed (${s.identity.replace(/^Developer ID Installer: /, "")})` : "unsigned";
    },
    groupLabel(target) {
      if (target === "allDevices") return "All devices";
      if (target === "allUsers") return "All users";
      return this.groupNames[target] || target;
    },
    iconUrl() {
      return `/api/macos/projects/${encodeURIComponent(this.selected)}/icon?v=${this.iconBust}`;
    },
    signValue() { return this.sign === "default" ? null : this.sign === "on"; },

    // -- actions -----------------------------------------------------------------------
    async build() {
      await this.startJob("build", { sign: this.signValue() });
    },
    async publish() {
      const d = this.detail;
      const target = d.app_id ? `update "${this.intuneCfg.displayName || d.name}" in Intune` : "create a NEW app in Intune";
      const n = this.assignments.length;
      const msg = `This will ${target}` +
        (n ? ` and REPLACE its assignments with the ${n} from the recipe.` : ".") + "\n\nContinue?";
      if (!confirm(msg)) return;
      await this.startJob("publish", { sign: this.signValue(), force_upload: this.forceUpload });
    },
    async startJob(kind, body) {
      try {
        const job = await api.post(`/api/macos/projects/${encodeURIComponent(this.selected)}/${kind}`, body);
        Alpine.store("console").follow(job);
        await this.loadDetail();
        this.loadProjects();
      } catch (e) {
        Alpine.store("toast").error(e.message);
      }
    },
    async onJobFinished(job) {
      if (!job || !job.project) return;
      await this.loadProjects();
      if (job.project === this.selected) await this.loadDetail();
      if (job.status === "succeeded" && job.kind === "publish" && job.result) {
        const r = job.result;
        Alpine.store("toast").show(r.uploaded ? `Published ${r.version} to Intune` : "Intune metadata and assignments updated", "ok");
      } else if (job.status === "succeeded" && job.kind === "build" && job.result) {
        Alpine.store("toast").show(`Built ${job.result.pkg}`, "ok");
      }
    },
    async viewScript(which, title) {
      try {
        const s = await api.get(`/api/macos/projects/${encodeURIComponent(this.selected)}/scripts/${which}`);
        this.script = { title, ...s };
      } catch (e) {
        Alpine.store("toast").error(e.message);
      }
    },
  };
}
