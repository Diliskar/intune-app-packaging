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

    // editing (M3)
    editing: false,
    tab: "source",
    draft: null,
    scriptDrafts: {},       // rel -> content being edited
    scriptOriginal: {},     // rel -> content on disk when loaded (null = new file)
    editor: null,           // {slot, rel} for the open script editor
    payloadFolder: "/Library/Preferences",
    uploads: [],            // {name, loaded, total}
    review: null,           // dry-run result
    saving: false,
    identities: [],
    groupQuery: {},         // assignment row index -> search text
    groupResults: [],
    groupRow: null,
    _groupTimer: null,
    dropActive: false,

    // new-package wizard (M4)
    wizard: null,           // {step: source|inspect|details, ...}

    async init() {
      await this.loadProjects();
      let saved = null;
      try { saved = localStorage.getItem("macpkg.macos.project"); } catch { /* ignore */ }
      const first = this.projects.find((p) => p.name === saved) || this.projects[0];
      if (first) await this.open(first.name);
      bus.addEventListener("job-finished", (ev) => this.onJobFinished(ev.detail));
      bus.addEventListener("auth-changed", () => this.loadLive());
      bus.addEventListener("projects-dir-changed", () => this.onProjectsDirChanged());
      Alpine.store("settings").unsavedGuards.push(() => this.editing && this.dirty);
      window.addEventListener("focus", () => { if (!this.editing) this.loadProjects(); });
      window.addEventListener("beforeunload", (ev) => { if (this.editing && this.dirty) { ev.preventDefault(); ev.returnValue = ""; } });
    },

    status(s) { return MACOS_STATUS[s] || { label: s, cls: "" }; },

    // Settings switched to another projects folder: nothing on screen belongs to it.
    async onProjectsDirChanged() {
      Object.assign(this, { editing: false, wizard: null, selected: null, detail: null, detailError: null,
                            script: null, intune: null, intuneError: null, projects: [], loading: true });
      await this.loadProjects();
      if (this.projects[0]) await this.open(this.projects[0].name);
    },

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
      if (name === this.selected && !this.wizard) return;
      if (this.editing && this.dirty && !confirm("Discard unsaved changes?")) return;
      this.editing = false;
      this.wizard = null;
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

    // -- new-package wizard (M4) --------------------------------------------------------
    newPackage() {
      if (this.editing && this.dirty && !confirm("Discard unsaved changes?")) return;
      this.editing = false;
      this.draft = null;
      this.wizard = { step: "source", error: null, upload: null, info: null, form: null,
                      folderTouched: false, identifierTouched: false, displayTouched: false, creating: false, dropActive: false };
    },
    cancelWizard() {
      if (this.wizard?._es) this.wizard._es.close();
      this.wizard = null;
    },
    async wizardChoose() {
      const path = await Alpine.store("picker").open({ title: "Choose the installer (.dmg, .pkg or .app)", accept: "installer" });
      if (path) await this.wizardInspect({ path }, path);
    },
    async wizardPickUpload() {
      const [file] = await this.pickFiles(".dmg,.pkg,.mpkg");
      if (file) await this.wizardUpload(file);
    },
    wizardDrop(ev) {
      this.wizard.dropActive = false;
      const file = ev.dataTransfer?.files?.[0];
      if (file) this.wizardUpload(file);
    },
    async wizardUpload(file) {
      const w = this.wizard;
      w.error = null;
      w.upload = { name: file.name, loaded: 0, total: file.size };
      try {
        const r = await api.upload("/api/macos/incoming", file, (loaded, total) => {
          this.wizard.upload.loaded = loaded;   // through the reactive proxy (see HANDOVER: Alpine pitfalls)
          this.wizard.upload.total = total;
        });
        if (!this.wizard) return;
        this.wizard.upload = null;
        await this.wizardInspect({ incoming_id: r.id }, null);
      } catch (e) {
        if (this.wizard) Object.assign(this.wizard, { upload: null, error: e.message });
      }
    },
    async wizardInspect(body, path) {
      const w = this.wizard;
      w.error = null;
      try {
        const job = await api.post("/api/macos/inspect", body);
        Alpine.store("console").follow(job);
        Object.assign(w, { step: "inspect", path, jobId: job.id });
        // Own subscription: the console may switch to another job meanwhile.
        w._es = api.followJob(job.id, {
          status: (e) => {
            if (!this.wizard || this.wizard.jobId !== job.id) return;
            if (e.status === "succeeded") this.wizardDetected(e.result);
            if (e.status === "failed") Object.assign(this.wizard, { step: "source", error: e.error });
          },
          end: () => {},
        });
      } catch (e) {
        w.error = e.message;
      }
    },
    wizardDetected(info) {
      const s = info.suggested;
      Object.assign(this.wizard, {
        step: "details", info,
        form: { name: s.name, folder: s.folder, identifier: s.identifier, publisher: s.publisher,
                display_name: s.name, description: "", copy_source: false },
      });
    },
    wizardSlug(name) { return (name || "").toLowerCase().replace(/[^a-z0-9]+/g, "") || "app"; },
    wizardNameChanged() {
      const w = this.wizard, f = w.form;
      if (!w.folderTouched) f.folder = this.wizardSlug(f.name);
      if (!w.identifierTouched) f.identifier = `${w.info.prefix}.${this.wizardSlug(f.name)}`;
      if (!w.displayTouched) f.display_name = f.name;
    },
    get wizardFolderTaken() {
      return !!this.wizard?.form && this.projects.some((p) => p.name.toLowerCase() === this.wizard.form.folder.toLowerCase());
    },
    get wizardValid() {
      const f = this.wizard?.form;
      return !!f && !!f.name.trim() && /^[A-Za-z0-9][A-Za-z0-9._ -]*$/.test(f.folder) && !this.wizardFolderTaken
        && /^[A-Za-z0-9-]+(\.[A-Za-z0-9_-]+)+$/.test(f.identifier.trim());
    },
    async wizardCreate() {
      const w = this.wizard, f = w.form, info = w.info;
      w.creating = true;
      try {
        const detail = await api.post("/api/macos/projects", {
          folder: f.folder.trim(), name: f.name.trim(), identifier: f.identifier.trim(), publisher: f.publisher,
          display_name: f.display_name, description: f.description,
          version: info.apps[0]?.version || info.pkg_version || null,
          source_path: info.uploaded ? null : info.source, incoming_id: info.incoming_id, copy_source: f.copy_source,
        });
        this.wizard = null;
        await this.loadProjects();
        this.selected = detail.name;
        try { localStorage.setItem("macpkg.macos.project", detail.name); } catch { /* ignore */ }
        this.detail = detail;
        this.detailError = null;
        this.iconBust = Date.now();
        Alpine.store("toast").show(`Created ${detail.name}. Add files, scripts and assignments, then Save.`, "ok", 7000);
        await this.startEdit();
        this.tab = "payload";
      } catch (e) {
        Alpine.store("toast").error(e.message);
        if (this.wizard) this.wizard.creating = false;
      }
    },

    // -- editing (M3) -------------------------------------------------------------------
    tabs: [
      ["source", "1 Source"], ["payload", "2 Payload"], ["scripts", "3 Scripts"],
      ["intune", "4 Intune"], ["assign", "5 Assignments"], ["signing", "6 Signing"],
    ],
    scriptSlots: MACOS_SCRIPT_SLOTS,

    // Editable as long as the YAML parses: an invalid recipe can then be fixed here.
    get canEdit() { return !!this.detail && Object.keys(this.detail.recipe || {}).length > 0; },
    async startEdit() {
      if (!this.canEdit) return;
      this.draft = macosDraftFromRecipe(this.detail.recipe);
      Object.assign(this, { scriptDrafts: {}, scriptOriginal: {}, editor: null, review: null, editing: true,
                            groupQuery: {}, groupResults: [], groupRow: null });
      this.tab = "source";
      try { this.identities = (await api.get("/api/settings")).identities; } catch { this.identities = []; }
    },
    cancelEdit() {
      if (this.dirty && !confirm("Discard unsaved changes?")) return;
      this.editing = false;
      this.draft = null;
    },
    // Reads the draft through Alpine's reactive proxy on purpose: `dirty` (and the Save button)
    // must re-evaluate whenever any field changes; unwrapping it (Alpine raw) would hide those reads.
    recipeOut() { return macosRecipeFromDraft(this.draft, this.detail.recipe); },
    changedScripts() {
      const out = {};
      for (const [rel, content] of Object.entries(this.scriptDrafts)) {
        if (content !== this.scriptOriginal[rel]) out[rel] = content;
      }
      return out;
    },
    get dirty() {
      if (!this.editing || !this.draft) return false;
      return JSON.stringify(this.recipeOut()) !== JSON.stringify(macosRecipeFromDraft(macosDraftFromRecipe(this.detail.recipe), this.detail.recipe))
        || Object.keys(this.changedScripts()).length > 0;
    },
    async openReview() {
      try {
        this.review = await api.put(`/api/macos/projects/${encodeURIComponent(this.selected)}?dry_run=true`,
          { recipe: this.recipeOut(), scripts: this.changedScripts(), expected_sha: this.detail.yaml_sha });
      } catch (e) {
        Alpine.store("toast").error(e.message);
      }
    },
    async save() {
      this.saving = true;
      try {
        this.detail = await api.put(`/api/macos/projects/${encodeURIComponent(this.selected)}`,
          { recipe: this.recipeOut(), scripts: this.changedScripts(), expected_sha: this.detail.yaml_sha });
        Object.assign(this, { review: null, editing: false, draft: null, iconBust: Date.now() });
        Alpine.store("toast").show("Saved", "ok");
        this.loadProjects();
        this.loadLive();
      } catch (e) {
        Alpine.store("toast").error(e.message);
      } finally {
        this.saving = false;
      }
    },

    // uploads ------------------------------------------------------------------------------
    async uploadOne(kind, file) {
      const url = (overwrite) => `/api/macos/projects/${encodeURIComponent(this.selected)}/upload?kind=${kind}` +
        (overwrite ? "&overwrite=true" : "");
      // Mutate the entry through the reactive array (not the plain object we pushed),
      // otherwise Alpine never sees the progress, nor the removal.
      const id = Math.random();
      this.uploads.push({ id, name: file.name, loaded: 0, total: file.size });
      const entry = this.uploads[this.uploads.length - 1];
      const progress = (loaded, total) => { entry.loaded = loaded; entry.total = total; };
      try {
        try {
          return await api.upload(url(false), file, progress);
        } catch (e) {
          if (e.status !== 409 || !confirm(`${e.message}. Replace it?`)) throw e;
          return await api.upload(url(true), file, progress);
        }
      } catch (e) {
        Alpine.store("toast").error(`Upload of ${file.name} failed: ${e.message}`);
        return null;
      } finally {
        this.uploads = this.uploads.filter((u) => u.id !== id);
      }
    },
    pickFiles(accept, multiple = false) {
      return new Promise((resolve) => {
        const input = document.createElement("input");
        input.type = "file";
        input.multiple = multiple;
        if (accept) input.accept = accept;
        input.onchange = () => resolve([...input.files]);
        input.click();
      });
    },
    async uploadSource() {
      const [file] = await this.pickFiles(".dmg,.pkg,.mpkg");
      if (!file) return;
      const r = await this.uploadOne("source", file);
      if (r) this.draft.source = r.rel;
    },
    async chooseSource() {
      const path = await Alpine.store("picker").open({ title: "Choose the installer (.dmg, .pkg or .app)", accept: "installer" });
      if (path) this.draft.source = path;
    },

    // payload ------------------------------------------------------------------------------
    destFor(name) {
      const folder = (this.payloadFolder || "/").replace(/\/+$/, "");
      return `${folder}/${name}`;
    },
    async addPayloadFiles(files) {
      for (const file of files) {
        const r = await this.uploadOne("file", file);
        if (r) this.draft.files.push({ src: r.rel, dest: this.destFor(file.name), mode: "0644" });
      }
    },
    async uploadPayload() { await this.addPayloadFiles(await this.pickFiles(null, true)); },
    async choosePayload() {
      const path = await Alpine.store("picker").open({ title: "Add a file from this Mac (referenced, not copied)", accept: "any" });
      if (path) this.draft.files.push({ src: path, dest: this.destFor(path.split("/").pop()), mode: "0644" });
    },
    onDrop(ev) {
      this.dropActive = false;
      const files = [...(ev.dataTransfer?.files || [])];
      if (files.length) this.addPayloadFiles(files);
    },
    modeValid(m) { return !m || /^0?[0-7]{3}$/.test(m); },

    // scripts ------------------------------------------------------------------------------
    slotPath(slot) {
      return slot.where === "scripts" ? this.draft.scripts[slot.key] : this.draft.intune[slot.key];
    },
    setSlotPath(slot, value) {
      if (slot.where === "scripts") this.draft.scripts[slot.key] = value;
      else this.draft.intune[slot.key] = value;
    },
    editable(rel) { return !!rel && !rel.startsWith("/") && rel.startsWith("scripts/") && !rel.includes(".."); },
    async editScript(slot) {
      const rel = this.slotPath(slot);
      if (!this.editable(rel)) {
        Alpine.store("toast").error("Only scripts inside the project's scripts/ folder can be edited here.");
        return;
      }
      if (!(rel in this.scriptDrafts)) {
        try {
          const f = await api.get(`/api/macos/projects/${encodeURIComponent(this.selected)}/file?rel=${encodeURIComponent(rel)}`);
          this.scriptDrafts[rel] = f.content;
          this.scriptOriginal[rel] = f.content;
        } catch (e) {
          if (e.status !== 404) { Alpine.store("toast").error(e.message); return; }
          this.scriptDrafts[rel] = MACOS_SCRIPT_TEMPLATES[slot.where];
          this.scriptOriginal[rel] = null;
        }
      }
      this.editor = { slot, rel };
    },
    async newScript(slot) {
      let rel = slot.file;
      const used = new Set(this.scriptSlots.map((s) => this.slotPath(s)).filter(Boolean));
      for (let i = 2; used.has(rel); i++) rel = slot.file.replace(/\.sh$/, `-${i}.sh`);
      this.setSlotPath(slot, rel);
      await this.editScript(slot);
    },
    async uploadScript(slot) {
      const [file] = await this.pickFiles(".sh,.zsh,.bash,.py,text/x-shellscript");
      if (!file) return;
      const r = await this.uploadOne("script", file);
      if (r) {
        delete this.scriptDrafts[r.rel];
        this.setSlotPath(slot, r.rel);
      }
    },
    removeScript(slot) {
      if (this.editor && this.editor.slot.key === slot.key) this.editor = null;
      this.setSlotPath(slot, "");
    },
    editorKeydown(ev) {
      if (ev.key !== "Tab") return;
      ev.preventDefault();
      const el = ev.target;
      const [a, b] = [el.selectionStart, el.selectionEnd];
      el.setRangeText("    ", a, b, "end");
      this.scriptDrafts[this.editor.rel] = el.value;
    },

    // icon -----------------------------------------------------------------------------------
    draftIconUrl() {
      const icon = this.draft?.intune.icon;
      if (!icon) return null;
      if (!icon.startsWith("/")) return `/api/macos/projects/${encodeURIComponent(this.selected)}/raw?rel=${encodeURIComponent(icon)}&v=${this.iconBust}`;
      return icon === this.detail.recipe?.intune?.icon && this.detail.has_icon ? this.iconUrl() : null;
    },
    async uploadIcon() {
      const [file] = await this.pickFiles(".png,.jpg,.jpeg");
      if (!file) return;
      const r = await this.uploadOne("icon", file);
      if (r) { this.draft.intune.icon = r.rel; this.iconBust = Date.now(); }
    },
    async chooseIcon() {
      const path = await Alpine.store("picker").open({ title: "Choose an icon (PNG or JPG)", accept: "image" });
      if (path) this.draft.intune.icon = path;
    },

    // assignments --------------------------------------------------------------------------
    addAssignment() {
      this.draft.intune.assignments.push({ intent: "required", group: "", exclude: false, _hadExclude: false });
    },
    groupInput(i, text) {
      this.groupQuery[i] = text;
      this.draft.intune.assignments[i].group = text;   // a typed name or id also works (resolved on publish)
      this.groupRow = i;
      clearTimeout(this._groupTimer);
      if (!Alpine.store("auth").signedIn || text.trim().length < 2) { this.groupResults = []; return; }
      this._groupTimer = setTimeout(async () => {
        try {
          const results = await api.get(`/api/groups?q=${encodeURIComponent(text.trim())}`);
          if (this.groupRow === i) this.groupResults = results;
        } catch { this.groupResults = []; }
      }, 300);
    },
    pickGroup(i, id, name) {
      const a = this.draft.intune.assignments[i];
      a.group = id;
      if (id === "allDevices" || id === "allUsers") a.exclude = false;
      if (name) this.groupNames = { ...this.groupNames, [id]: name };
      this.groupQuery[i] = undefined;
      this.groupResults = [];
      this.groupRow = null;
    },
    groupFieldValue(i) {
      const q = this.groupQuery[i];
      return q !== undefined ? q : this.groupLabel(this.draft.intune.assignments[i].group);
    },
    closeGroupSearch(i) {
      setTimeout(() => { if (this.groupRow === i) { this.groupRow = null; this.groupResults = []; this.groupQuery[i] = undefined; } }, 200);
    },
  };
}
