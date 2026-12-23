// macOS platform: project list + project detail (read-only in M2) + Build / Publish.
"use strict";

const MACOS_STATUS = {
  new: { label: "Not published", cls: "" },
  published: { label: "Published", cls: "ok" },
  changed: { label: "Changed", cls: "warn" },
  nosource: { label: "Installer missing", cls: "warn" },
  error: { label: "Problem", cls: "err" },
};

// The projects that match a search: every word has to be in the name, folder, publisher or package identifier.
function macosSearch(projects, text) {
  const words = text.toLowerCase().split(/\s+/).filter(Boolean);
  return projects.filter((p) => {
    const hay = [p.display_name, p.name, p.publisher, p.identifier].filter(Boolean).join("\n").toLowerCase();
    return words.every((w) => hay.includes(w));
  });
}

function macosView() {
  return {
    projects: [],
    search: "",           // the search field of the sidebar
    // "All apps": the projects as cards in the content area. It stays set behind the wizard and the
    // import, so cancelling those leads back to it; opening a project ends it.
    catalogue: false,
    catalogueSearch: "",  // its own search field; kept while a project is open
    loading: true,
    selected: null,       // project name
    detail: null,
    detailError: null,
    intune: null,         // live app state from Intune
    intuneError: null,
    groupNames: {},
    scopeTags: { loaded: false, tags: [], error: null },    // the tenant's (GET /api/scope-tags)
    tagInput: "",         // the scope tag being typed or picked in the editor
    deleteView: null,     // the open "Delete from Intune" dialog: {project, app_id, name, app, gone}
    deletePreparing: false,
    // Live check of the assignment groups (POST /api/groups/check). `sig` is the list it was
    // made for: results are only shown while the list on screen is still that one.
    groupCheck: { sig: null, byIndex: {}, error: null },
    preflighting: false,
    planView: null,       // the open Publish preview: the plan from the server, plus `options`
    _planAfterSignIn: false,
    _checkTimer: null,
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
    // payload tree (model: platform/macos-recipe.js)
    payloadSel: { kind: "folder", path: "/Library/Preferences" },   // or {kind: "installer", path} / {kind: "file", index}
    payloadClosed: {},      // path -> true for collapsed nodes
    payloadFolders: [],     // folders made here that hold nothing yet (not part of the recipe)
    payloadDirs: {},        // src -> true for added items known to be folders
    payloadOver: null,      // key of the row a drag is over
    payloadDrag: null,      // index of the added file being dragged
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
    // import from Intune (phase 2)
    importer: null,         // {step: apps|app, apps, filter, app (preview), form, ...}
    // Update…: a new installer for the open project (phase 2)
    updater: null,          // {step: source|inspect|compare, info, check, copy_source, remove_old, ...}
    // new versions: what the recipe's update source said is part of the project (detail.updates, p.update)
    updateChecking: false,  // "Check now" is asking
    caskSearch: null,       // the open catalogue search: {q, loading, loaded, results, error, picking, catalogue}
    _caskTimer: null,
    _updatesAsked: 0,       // when the server was last told to look (it decides which projects are due)

    async init() {
      await this.loadProjects();
      let saved = null, catalogue = false;
      try {
        saved = localStorage.getItem("macpkg.macos.project");
        catalogue = localStorage.getItem("macpkg.macos.catalogue") === "1";
      } catch { /* ignore */ }
      const first = this.projects.find((p) => p.name === saved) || this.projects[0];
      const opened = first ? this.open(first.name) : null;
      if (catalogue) this.setCatalogue(true);       // the page was left there; the project waits behind it
      await opened;
      bus.addEventListener("job-finished", (ev) => this.onJobFinished(ev.detail));
      bus.addEventListener("auth-changed", (ev) => this.onAuthChanged(ev.detail));
      bus.addEventListener("projects-dir-changed", () => this.onProjectsDirChanged());
      // Back after an interruption: what is on screen may be stale (an open edit is left alone).
      bus.addEventListener("server-back", () => { this.loadProjects(); if (!this.editing) this.loadDetail(); });
      this.$watch("assignSig", () => this.scheduleGroupCheck());
      Alpine.store("settings").unsavedGuards.push(() => this.editing && this.dirty);
      window.addEventListener("focus", () => { if (!this.editing) { this.loadProjects(); this.checkUpdates(); } });
      this.checkUpdates();
      window.addEventListener("beforeunload", (ev) => { if (this.editing && this.dirty) { ev.preventDefault(); ev.returnValue = ""; } });
    },

    status(s) { return MACOS_STATUS[s] || { label: s, cls: "" }; },

    onAuthChanged(signedIn) {
      this.scopeTags = { loaded: false, tags: [], error: null };       // maybe another tenant, or a new permission
      this.deleteView = null;
      this.loadLive();
      if (this.importer?.step === "apps") this.importLoadApps();
      // "Sign in to compare" in the Publish preview: now there is something to compare with.
      const again = this._planAfterSignIn;
      this._planAfterSignIn = false;
      if (again && signedIn && this.detail && !this.flow && !this.editing) this.publish();
    },

    // -- search and the catalogue ("All apps") -----------------------------------------
    get sidebarProjects() { return macosSearch(this.projects, this.search); },
    get catalogueProjects() {
      return macosSearch(this.projects, this.catalogueSearch)
        .sort((a, b) => a.display_name.localeCompare(b.display_name, undefined, { sensitivity: "base", numeric: true }));
    },
    get catalogueShown() { return this.catalogue && !this.wizard && !this.importer && !this.updater; },
    setCatalogue(on) {
      this.catalogue = on;
      try {
        if (on) localStorage.setItem("macpkg.macos.catalogue", "1");
        else localStorage.removeItem("macpkg.macos.catalogue");
      } catch { /* ignore */ }
    },
    toggleCatalogue() {
      if (this.catalogueShown) return this.setCatalogue(false);
      if (this.editing && this.dirty && !confirm("Discard unsaved changes?")) return;
      this.editing = false;
      this.draft = null;
      this.cancelWizard();
      this.importer = null;
      this.cancelUpdate();
      this.setCatalogue(true);
    },

    // Settings switched to another projects folder: nothing on screen belongs to it.
    async onProjectsDirChanged() {
      this.cancelUpdate();
      this.search = this.catalogueSearch = "";
      Object.assign(this, { editing: false, wizard: null, importer: null, selected: null, detail: null, detailError: null,
                            script: null, intune: null, intuneError: null, projects: [], loading: true });
      await this.loadProjects();
      if (this.projects[0]) await this.open(this.projects[0].name);
    },

    async loadProjects() {
      try {
        this.projects = await api.get("/api/macos/projects");
      } catch (e) {
        // No connection, or a restarted server: the banner at the top already says so.
        if (e.code !== "offline" && e.code !== "session_locked") Alpine.store("toast").error(`Could not load projects: ${e.message}`);
      } finally {
        this.loading = false;
      }
    },

    async open(name) {
      if (name === this.selected && !this.flow) return;
      if (this.editing && this.dirty && !confirm("Discard unsaved changes?")) return;
      this.editing = false;
      this.wizard = null;
      this.importer = null;
      this.cancelUpdate();
      this.setCatalogue(false);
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
      this.scheduleGroupCheck(0);
      this.loadScopeTags();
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

    // -- new versions ------------------------------------------------------------------
    // A project whose recipe names an update source (the app's own feed) is asked about now and
    // then while the page is open. A check only reads: what it finds is shown, and "Get …" takes
    // it through Update… and the publish preview like any other installer.
    async checkUpdates(force = false) {
      const now = Date.now();
      if (!force && now - this._updatesAsked < 30 * 60 * 1000) return;
      this._updatesAsked = now;
      try {
        const r = await api.post(`/api/macos/updates/check${force ? "?force=true" : ""}`, {});
        if (!r.checked.length) return;
        await this.loadProjects();
        if (r.checked.includes(this.selected)) await this.reloadUpdates();
      } catch {
        this._updatesAsked = 0;       // a look in the background: the next occasion tries again
      }
    },
    // The project's installer or update source may have changed (a new project, a saved edit, an
    // update): the server asks whatever is due because of that. Not waited for.
    recheckUpdates() {
      this._updatesAsked = 0;
      this.checkUpdates();
    },
    // Only the answer of the check: an open edit, or anything else on screen, is left alone.
    async reloadUpdates() {
      const name = this.selected;
      try {
        const d = await api.get(`/api/macos/projects/${encodeURIComponent(name)}`);
        if (this.selected === name && this.detail && !d.error) this.detail.updates = d.updates;
      } catch { /* the next load shows it */ }
    },
    async checkNow() {
      const name = this.selected;
      this.updateChecking = true;
      try {
        const r = await api.post(`/api/macos/projects/${encodeURIComponent(name)}/check`, {});
        if (this.selected === name && this.detail) this.detail.updates = r.updates;
        this.loadProjects();
      } catch (e) {
        Alpine.store("toast").error(`Could not look for a new version: ${e.message}`);
      } finally {
        this.updateChecking = false;
      }
    },
    // Name the feed in the recipe (or, with null, none): the server asks it right away.
    async watchFeed(feed) {
      const name = this.selected;
      this.updateChecking = true;
      try {
        const detail = await api.put(`/api/macos/projects/${encodeURIComponent(name)}/updates`, { sparkle: feed || null });
        if (this.selected !== name) return;
        Object.assign(this, { detail, detailError: null });
        this.loadProjects();
        Alpine.store("toast").show(feed ? `Watching ${this.linkHost(feed)} for new versions.` : "No longer watching for new versions.", "ok");
      } catch (e) {
        Alpine.store("toast").error(e.message);
      } finally {
        this.updateChecking = false;
      }
    },
    // The Homebrew cask catalogue, for an app without a feed of its own: the server looks for entries
    // that install this app (file name, bundle id, name); what is typed narrows the list. Picking one
    // names it in the recipe, as watchFeed() does with a feed.
    async openCaskSearch() {
      this.caskSearch = { project: this.selected, q: "", loading: false, loaded: false, results: [], error: null, picking: null, catalogue: null };
      await this.caskSearchRun();
    },
    caskSearchInput(text) {
      if (!this.caskSearch) return;
      this.caskSearch.q = text;
      clearTimeout(this._caskTimer);
      this._caskTimer = setTimeout(() => this.caskSearchRun(), 300);
    },
    async caskSearchRun() {
      const s = this.caskSearch;
      if (!s) return;
      const q = s.q.trim();
      Object.assign(s, { loading: true, error: null });
      try {
        const r = await api.get(`/api/macos/projects/${encodeURIComponent(s.project)}/casks?q=${encodeURIComponent(q)}`);
        if (this.caskSearch !== s || s.q.trim() !== q) return;       // closed, or typed on meanwhile
        Object.assign(s, { results: r.results, catalogue: r.catalogue, loaded: true });
      } catch (e) {
        if (this.caskSearch === s) Object.assign(s, { error: e.message, results: [] });
      } finally {
        if (this.caskSearch === s && s.q.trim() === q) s.loading = false;
      }
    },
    async pickCask(token) {
      const s = this.caskSearch;
      if (!s || s.picking !== null) return;
      s.picking = token;
      try {
        const detail = await api.put(`/api/macos/projects/${encodeURIComponent(s.project)}/updates`, { cask: token });
        if (this.caskSearch !== s) return;
        this.caskSearch = null;
        if (this.selected === s.project) Object.assign(this, { detail, detailError: null });
        this.loadProjects();
        Alpine.store("toast").show(`Watching the catalogue's entry ${token} for new versions.`, "ok");
      } catch (e) {
        if (this.caskSearch === s) Object.assign(s, { picking: null, error: e.message });
      }
    },
    // The check's answer in words (the templates only place them).
    get tracked() { return this.detail?.updates || null; },
    get trackAvailable() { return this.tracked?.state === "available" ? this.tracked : null; },
    // What the note with "Get …" is shown for: a newer version, and any version while the project
    // has no installer and nothing published (nothing to compare with: trackFirst).
    get trackFirst() { return this.tracked?.unknown === "no_installer"; },
    get trackOffer() { return this.trackAvailable || (this.trackFirst ? this.tracked : null); },
    get trackLine() {
      const u = this.tracked;
      if (!u) return "";
      const v = u.found?.version;
      return {
        unchecked: "not asked yet",
        error: `could not be read (${u.error})`,
        available: `${v} is available`,
        staged: `${v} is in the project and not published yet`,
        current: u.same_file ? `nothing new to get (it names ${v})` : `up to date (it offers ${v})`,
        unknown: { no_installer: `it offers ${v}; the project has no installer yet`,
                   not_inspected: `it offers ${v}; the project's installer was not inspected yet`,
                 }[u.unknown] || `it offers ${v}; whether that is newer can't be told`,
      }[u.state] || "";
    },
    get trackClass() {
      return { available: "ok-text", error: "warn-text" }[this.tracked?.state] || "";
    },
    // What the answer comes with when nothing is offered ("available" shows its notes in the note box).
    get trackNotes() {
      const u = this.tracked;
      return u && !this.trackOffer ? (u.notes || []) : [];
    },
    // An earlier answer is shown although the last look failed.
    get trackStale() {
      const u = this.tracked;
      return u && u.error && u.state !== "error" ? `The last check failed (${u.error}); this is the answer of ${fmt.date(u.found_at)}.` : "";
    },
    get trackHave() {
      const u = this.tracked;
      if (!u?.current_version) return "";
      return `${u.current_from === "intune" ? "In Intune" : "In the project"}: ${u.current_version}.`;
    },
    // Not watched: what the installer says about a feed. "found" (detail.installer.feed), "ask"
    // (not looked at yet: an inspection finds out), "pkg" / "none" (nothing to find).
    get feedHint() {
      const d = this.detail;
      if (!d || d.updates) return "";
      const ins = d.installer || {};
      if (ins.feed) return "found";
      if (d.source?.exists === false) return "";
      if (!ins.known || !ins.feed_looked) return "ask";
      return ins.kind === "pkg" ? "pkg" : "none";
    },
    // While editing: the feed the installer names, when the field holds something else.
    get feedSuggestion() {
      const feed = this.detail?.installer?.feed;
      return this.editing && this.draft && feed && String(this.draft.updates_sparkle || "").trim() !== feed ? feed : "";
    },

    // -- derived ---------------------------------------------------------------------
    // The wizard, the import, an update or the catalogue has the content area: the open project is not shown.
    get flow() { return !!(this.wizard || this.importer || this.updater || this.catalogue); },
    get recipe() { return this.detail?.recipe || {}; },
    // Nothing was built, inspected or uploaded here yet (a recipe written by hand, an import):
    // a missing installer is then one to get for the first time.
    get installerNeverSeen() { return !this.detail?.installer?.known && !this.detail?.state?.fingerprint; },
    get intuneCfg() { return this.recipe.intune || {}; },
    get assignments() { return this.intuneCfg.assignments || []; },
    get busy() { return !!this.detail?.active_job || this.consoleBusyHere || this.preflighting; },
    // -- scope tags -------------------------------------------------------------------------
    // Reading their names is an optional permission: without it, ids are shown and can be typed.
    async loadScopeTags() {
      if (this.scopeTags.loaded || !Alpine.store("auth").signedIn) return;
      const asked = this.scopeTags;
      asked.loaded = true;
      try {
        const r = await api.get("/api/scope-tags");
        if (this.scopeTags === asked) this.scopeTags = { loaded: true, tags: r.tags, error: r.error };
      } catch {
        asked.loaded = false;         // the next load tries again
      }
    },
    tagLabel(tag) {
      const known = this.scopeTags.tags.find((t) => t.id === String(tag));
      return known ? known.displayName : String(tag) === "0" ? "Default" : /^\d+$/.test(tag) ? `id ${tag}` : String(tag);
    },
    get recipeTags() { return [].concat(this.intuneCfg.scopeTags ?? []).map((t) => this.tagLabel(t)).join(", "); },
    get liveTags() { return (this.intune?.roleScopeTagIds || []).map((t) => this.tagLabel(t)).join(", "); },
    // A name that is known is kept as its id: that survives a rename and needs no lookup to publish.
    addTag() {
      const text = this.tagInput.trim();
      this.tagInput = "";
      if (!text || !this.draft) return;
      const known = this.scopeTags.tags.find((t) => t.displayName.toLowerCase() === text.toLowerCase());
      const tag = known ? known.id : text;
      if (!this.draft.intune.scopeTags.includes(tag)) this.draft.intune.scopeTags.push(tag);
    },
    removeTag(tag) { this.draft.intune.scopeTags = this.draft.intune.scopeTags.filter((t) => t !== tag); },
    get consoleBusyHere() {
      const c = Alpine.store("console");
      return c.running && c.job?.project === this.selected;
    },
    get passthrough() {
      const d = this.detail;
      return d && d.source?.kind === "pkg" && d.source.exists !== false && !d.files?.length && !d.scripts?.preinstall && !d.scripts?.postinstall;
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

    // -- assignment check ----------------------------------------------------------------
    // The assignments on screen: the draft while editing, else the saved recipe.
    checkRows() {
      const list = this.editing && this.draft ? this.draft.intune.assignments : this.assignments;
      return list.map((a, i) => ({ i, intent: a.intent || "required", group: String(a.group ?? a.target ?? "").trim(), exclude: !!a.exclude }))
        .filter((r) => r.group);
    },
    get assignSig() { return JSON.stringify([this.selected, this.checkRows()]); },
    scheduleGroupCheck(delay = 700) {
      clearTimeout(this._checkTimer);
      this._checkTimer = setTimeout(() => {
        // Not while a group is being typed or picked: half a name is not worth a lookup.
        if (this.editing && this.groupRow !== null) this.scheduleGroupCheck();
        else this.runGroupCheck();
      }, delay);
    },
    // Returns the results (one per row of checkRows()), or null when nothing could be checked.
    async runGroupCheck() {
      clearTimeout(this._checkTimer);
      const sig = this.assignSig, rows = this.checkRows();
      const lookups = rows.some((r) => r.group !== "allDevices" && r.group !== "allUsers");
      if (!this.detail || !lookups || !Alpine.store("auth").signedIn) {
        this.groupCheck = { sig, byIndex: {}, error: null };
        return null;
      }
      try {
        const results = await api.post("/api/groups/check",
          { assignments: rows.map(({ intent, group, exclude }) => ({ intent, group, exclude })) });
        if (this.assignSig !== sig) return null;      // edited meanwhile: the watcher already asked again
        const byIndex = {}, names = {};
        results.forEach((r, k) => {
          byIndex[rows[k].i] = r;
          if (r.group_id && r.display_name) names[r.group_id] = r.display_name;
        });
        this.groupCheck = { sig, byIndex, error: null };
        this.groupNames = { ...this.groupNames, ...names };
        return results;
      } catch (e) {
        if (this.assignSig === sig) this.groupCheck = { sig, byIndex: {}, error: e.message };
        return null;
      }
    },
    checkFor(i) {
      const c = this.groupCheck;
      return c.sig === this.assignSig ? c.byIndex[i] || null : null;
    },
    checkMessage(i) { return this.checkFor(i)?.message || ""; },
    checkSummary(i) {
      const c = this.checkFor(i);
      if (!c || c.message) return "";
      // A name typed by hand: show which group it is.
      const named = c.group_id && c.group_id.toLowerCase() !== String(c.target || "").toLowerCase() ? c.group_id : "";
      return [c.summary, named].filter(Boolean).join(" · ");
    },
    checkClass(i) { return this.checkFor(i)?.level === "error" ? "err-text" : "warn-text"; },

    // -- actions -----------------------------------------------------------------------
    async build() {
      await this.startJob("build", { sign: this.signValue() });
    },
    // Publish opens a preview first: what happens to the package, the app details and the
    // assignments in Intune (GET .../plan, which changes nothing). The job starts from there.
    async publish() {
      const name = this.selected, options = { sign: this.signValue(), force_upload: this.forceUpload };
      this.preflighting = true;
      try {
        const q = `force_upload=${options.force_upload}` + (options.sign === null ? "" : `&sign=${options.sign}`);
        const plan = await api.get(`/api/macos/projects/${encodeURIComponent(name)}/plan?${q}`);
        if (this.selected !== name || this.flow) return;
        this.planView = { ...plan, options };
        // Intune could not be read although the page shows an account: the session has ended.
        if (!plan.signed_in && Alpine.store("auth").signedIn) Alpine.store("auth").expired();
      } catch (e) {
        if (e.code !== "offline" && e.code !== "session_locked") Alpine.store("toast").error(`Publish can't be prepared: ${e.message}`);
      } finally {
        this.preflighting = false;
      }
    },
    async confirmPublish() {
      const plan = this.planView;
      if (!plan || plan.errors.length > 0) return;
      this.planView = null;
      await this.startJob("publish", plan.options);
    },
    // Signed out, the preview has nothing to compare with: sign in, then it opens again by itself.
    planSignIn() {
      this.planView = null;
      this._planAfterSignIn = true;
      Alpine.store("auth").signIn();
    },
    // Delete the app in Intune: read it first, so the dialog says what goes. The project stays.
    async askDelete() {
      const name = this.selected, app_id = this.detail.app_id;
      this.deletePreparing = true;
      try {
        let app = null;
        try {
          app = await api.get(`/api/macos/projects/${encodeURIComponent(name)}/intune`);
        } catch (e) {
          if (e.status !== 404) throw e;        // 404: gone already, only the link is left to remove
        }
        if (this.selected !== name || this.flow || this.editing || this.detail?.app_id !== app_id) return;
        this.deleteView = { project: name, app_id, app, gone: !app, name: app?.displayName || this.intuneCfg.displayName || name };
      } catch (e) {
        if (e.code !== "offline" && e.code !== "session_locked") Alpine.store("toast").error(`Delete can't be prepared: ${e.message}`);
      } finally {
        this.deletePreparing = false;
      }
    },
    async confirmDelete() {
      const v = this.deleteView;
      this.deleteView = null;
      if (v && v.project === this.selected) await this.startJob("delete", { app_id: v.app_id });
    },
    // The plan in words (the template only places them).
    get planHeadline() {
      const p = this.planView;
      if (!p) return "";
      if (p.action === "create") return "A new app is created in Intune.";
      if (p.action === "upload") return `A new package is built and uploaded to “${p.display_name}” in Intune.`;
      return `App details and assignments of “${p.display_name}” are updated. The package in Intune stays as it is.`;
    },
    get planButton() {
      return { create: "Create the app", upload: "Upload and publish", metadata: "Publish" }[this.planView?.action] || "Publish";
    },
    get planAssignHead() {
      const p = this.planView;
      if (!p) return "";
      const n = p.assignments.length;
      return {
        new: "The new app gets these assignments:",
        replace: "Publish replaces the app's assignments with the recipe's list:",
        clear: "The recipe has no assignments, so Publish removes all that the app has in Intune:",
        unknown: n ? "Publish replaces whatever assignments the app has in Intune with these:"
          : "The recipe has no assignments, so Publish removes whatever assignments the app has in Intune.",
        none: p.app_id ? "None, in the recipe and in Intune: the app is not deployed to anyone."
          : "None: the new app is not deployed to anyone yet.",
      }[p.assignment_mode] || "";
    },
    // Taking the app away from everybody is said louder than the rest.
    get planAssignWarns() {
      const p = this.planView;
      return !!p && (p.assignment_mode === "clear" || (p.assignment_mode === "unknown" && p.assignments.length === 0));
    },
    planChange(change) {
      return { add: { label: "new", cls: "ok" }, remove: { label: "removed", cls: "err" }, change: { label: "changes", cls: "warn" },
               keep: { label: "stays", cls: "" } }[change] || null;
    },
    planTarget(a) { return a.name || a.target; },
    // Warnings that no assignment row already carries.
    get planNotes() {
      const p = this.planView;
      if (!p) return [];
      const said = new Set(p.assignments.map((a) => a.message).filter(Boolean));
      return p.warnings.filter((w) => !said.has(w));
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
        const done = r.uploaded ? `Published ${r.version} to Intune` : "Intune metadata and assignments updated";
        const w = r.warnings?.length || 0;
        if (w) Alpine.store("toast").show(`${done}, with ${w} warning${w > 1 ? "s" : ""} (see Activity)`, "warn", 12000);
        else Alpine.store("toast").show(done, "ok");
      } else if (job.status === "succeeded" && job.kind === "delete" && job.result) {
        Alpine.store("toast").show(job.result.existed ? `Deleted ${job.result.name} from Intune. The project was kept.`
          : "The app was no longer in Intune. The project is not linked to it any more.", "ok", 7000);
      } else if (job.status === "succeeded" && job.kind === "build" && job.result) {
        Alpine.store("toast").show(`Built ${job.result.pkg}`, "ok");
      } else if (job.status === "cancelled") {
        Alpine.store("toast").show(job.kind === "publish" ? "Publish cancelled. Nothing was changed in Intune." : "Build cancelled");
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
      this.importer = null;
      this.cancelUpdate();
      this.wizard = { step: "source", error: null, upload: null, info: null, form: null, url: "", link: null,
                      folderTouched: false, identifierTouched: false, displayTouched: false, creating: false, dropActive: false };
    },
    cancelWizard() {
      if (this.wizard?._es) this.wizard._es.close();
      this.wizard = null;
    },
    wizardChoose() { return this.flowChoose("wizard"); },
    wizardPickUpload() { return this.flowPickUpload("wizard"); },
    wizardDrop(ev) { return this.flowDrop("wizard", ev); },

    // Choosing and inspecting an installer: the first steps of the wizard and of Update….
    // `key` names the flow's state ("wizard" or "updater"): step source -> inspect -> flowDetected().
    async flowChoose(key) {
      const path = await Alpine.store("picker").open({ title: "Choose the installer (.dmg, .pkg, .app or .zip)", accept: "installer" });
      if (path && this[key]) await this.flowInspect(key, { path }, path);
    },
    async flowPickUpload(key) {
      const [file] = await this.pickFiles(".dmg,.pkg,.mpkg,.zip");
      if (file && this[key]) await this.flowUpload(key, file);
    },
    flowDrop(key, ev) {
      this[key].dropActive = false;
      const file = ev.dataTransfer?.files?.[0];
      if (file) this.flowUpload(key, file);
    },
    // A link instead of a file: the server downloads it, then inspects it (one job).
    async flowUrl(key) {
      const w = this[key];
      const url = (w.url || "").trim();
      if (!url) return;
      if (!/^https:\/\/[^\s/]+\/\S*$/i.test(url) && !/^http:\/\/(127\.0\.0\.1|localhost)(:\d+)?\/\S*$/i.test(url)) {
        w.error = "Enter the https link to a .dmg, .pkg or .zip, like https://example.com/downloads/App.dmg.";
        return;
      }
      await this.flowInspect(key, { url }, null);
    },
    // "Zip archive containing an app": what was chosen, and what it holds.
    sourceTypeText(type, kind) {
      const what = { dmg: "Disk image", pkg: "Installer package", mpkg: "Installer package", app: "Application", zip: "Zip archive" }[type] || "Installer";
      return type === "dmg" || type === "zip" ? `${what} containing ${kind === "app" ? "an app" : "a pkg"}` : what;
    },
    linkHost(url) { return (/^[a-z]+:\/\/([^/:?#]+)/i.exec(url || "") || [])[1] || ""; },
    signerText(signer) {
      return signer?.team_id ? `${signer.name || "Team"} (${signer.team_id})` : "Not signed";
    },
    async flowUpload(key, file) {
      const w = this[key];
      w.error = null;
      w.upload = { name: file.name, loaded: 0, total: file.size };
      try {
        const r = await api.upload("/api/macos/incoming", file, (loaded, total) => {
          if (this[key] !== w) return;
          this[key].upload.loaded = loaded;   // through the reactive proxy (see HANDOVER: Alpine pitfalls)
          this[key].upload.total = total;
        });
        if (this[key] !== w) return;
        this[key].upload = null;
        await this.flowInspect(key, { incoming_id: r.id }, null);
      } catch (e) {
        if (this[key] === w) Object.assign(this[key], { upload: null, error: e.message });
      }
    },
    async flowInspect(key, body, path) {
      const w = this[key];
      w.error = null;
      try {
        const job = await api.post("/api/macos/inspect", body);
        Alpine.store("console").follow(job);
        if (w._es) w._es.close();           // an earlier inspection of this flow: its answer is not wanted any more
        Object.assign(w, { step: "inspect", path, link: body.url || null, jobId: job.id });
        const mine = () => this[key] && this[key].jobId === job.id;
        // Own subscription: the console may switch to another job meanwhile.
        w._es = api.followJob(job.id, {
          status: (e) => {
            if (!mine()) return;
            if (e.status === "succeeded") this.flowDetected(key, e.result);
            if (e.status === "failed") Object.assign(this[key], { step: "source", error: e.error });
          },
          end: () => {},
          error: (closed) => {      // the server went away for good: don't leave the spinner turning
            if (closed && mine() && this[key].step === "inspect") {
              Object.assign(this[key], { step: "source", error: `The connection to the server was lost while ${this[key].link ? "downloading" : "inspecting"}. Choose the installer again.` });
            }
          },
        });
      } catch (e) {
        w.error = e.message;
      }
    },
    flowDetected(key, info) {
      return key === "wizard" ? this.wizardDetected(info) : this.updateDetected(info);
    },
    wizardDetected(info) {
      const s = info.suggested;
      Object.assign(this.wizard, {
        step: "details", info,
        form: { name: s.name, folder: s.folder, identifier: s.identifier, publisher: s.publisher,
                display_name: s.name, description: "", copy_source: false, watch_feed: !!info.feed },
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
          watch_feed: !!info.feed && f.watch_feed,
        });
        this.wizard = null;
        await this.showCreated(detail);
        Alpine.store("toast").show(`Created ${detail.name}. Add files, scripts and assignments, then Save.`, "ok", 7000);
        await this.startEdit();
        this.tab = "payload";
      } catch (e) {
        Alpine.store("toast").error(e.message);
        if (this.wizard) this.wizard.creating = false;
      }
    },

    // A project the server has just made (wizard, import): list it and show it.
    async showCreated(detail) {
      await this.loadProjects();
      this.setCatalogue(false);
      this.selected = detail.name;
      if (!this.sidebarProjects.some((p) => p.name === detail.name)) this.search = "";    // or the list would hide it
      try { localStorage.setItem("macpkg.macos.project", detail.name); } catch { /* ignore */ }
      Object.assign(this, { detail, detailError: null, iconBust: Date.now(), script: null, showYaml: false,
                            forceUpload: false, sign: "default" });
      this.recheckUpdates();
    },

    // -- import from Intune (phase 2) ----------------------------------------------------
    // apps: the tenant's macOS PKG apps -> app: what a project made from one would hold -> the project.
    async importFromIntune() {
      if (this.editing && this.dirty && !confirm("Discard unsaved changes?")) return;
      this.editing = false;
      this.draft = null;
      this.cancelWizard();
      this.cancelUpdate();
      this.importer = { step: "apps", apps: [], loaded: false, loading: false, error: null, filter: "", opening: null,
                        app: null, form: null, folderTouched: false, identifierTouched: false, creating: false };
      await this.importLoadApps();
    },
    cancelImport() { this.importer = null; },
    async importLoadApps() {
      const im = this.importer;
      if (!im || !Alpine.store("auth").signedIn) return;
      Object.assign(im, { loading: true, error: null });
      try {
        const apps = await api.get("/api/macos/apps");
        if (this.importer === im) Object.assign(im, { apps, loaded: true });
      } catch (e) {
        // Signed out meanwhile: the view says so itself.
        if (this.importer === im && e.code !== "not_signed_in") im.error = e.message;
      } finally {
        if (this.importer === im) im.loading = false;
      }
    },
    get importApps() {
      const im = this.importer;
      if (!im) return [];
      const q = im.filter.trim().toLowerCase();
      if (!q) return im.apps;
      return im.apps.filter((a) => [a.displayName, a.publisher, a.primaryBundleId].some((v) => String(v || "").toLowerCase().includes(q)));
    },
    async importPick(app) {
      const im = this.importer;
      if (app.project) return this.open(app.project);
      Object.assign(im, { opening: app.id, error: null });
      this.loadScopeTags();
      try {
        const preview = await api.get(`/api/macos/apps/${encodeURIComponent(app.id)}`);
        if (this.importer !== im) return;
        Object.assign(im, { step: "app", app: preview, form: { ...preview.suggested }, folderTouched: false, identifierTouched: false });
      } catch (e) {
        if (this.importer === im) im.error = e.message;
      } finally {
        if (this.importer === im) im.opening = null;
      }
    },
    importBack() {
      Object.assign(this.importer, { step: "apps", app: null, form: null });
      this.importLoadApps();
    },
    importNameChanged() {
      const im = this.importer, f = im.form;
      if (!im.folderTouched) f.folder = this.wizardSlug(f.name);
      if (!im.identifierTouched) f.identifier = `${im.app.prefix}.${this.wizardSlug(f.name)}`;
    },
    importTarget(a) {
      return (a.exclude ? "not " : "") + ({ allDevices: "All devices", allUsers: "All users" }[a.group] || a.name || a.group);
    },
    // What comes along besides the metadata, in words.
    get importExtras() {
      const app = this.importer?.app;
      if (!app) return "";
      const scripts = [app.scripts.pre && "pre-install", app.scripts.post && "post-install"].filter(Boolean);
      return [scripts.length ? `Intune ${scripts.join(" and ")} script${scripts.length > 1 ? "s" : ""}` : "no Intune scripts",
              app.icon ? "icon" : "no icon"].join(", ");
    },
    get importFolderTaken() {
      const f = this.importer?.form;
      return !!f && this.projects.some((p) => p.name.toLowerCase() === f.folder.trim().toLowerCase());
    },
    get importValid() {
      const f = this.importer?.form;
      return !!f && !!f.name.trim() && /^[A-Za-z0-9][A-Za-z0-9._ -]*$/.test(f.folder.trim()) && !this.importFolderTaken
        && /^[A-Za-z0-9-]+(\.[A-Za-z0-9_-]+)+$/.test(f.identifier.trim());
    },
    async importCreate() {
      const im = this.importer, f = im.form;
      im.creating = true;
      try {
        const detail = await api.post("/api/macos/import",
          { app_id: im.app.id, folder: f.folder.trim(), name: f.name.trim(), identifier: f.identifier.trim() });
        this.importer = null;
        await this.showCreated(detail);
        const n = detail.import_warnings?.length || 0;
        if (n) Alpine.store("toast").show(`Imported ${detail.name}. ${n} thing${n > 1 ? "s" : ""} could not be taken over: see the note in the project.`, "warn", 12000);
        else Alpine.store("toast").show(`Imported ${detail.name}. Nothing was changed in Intune.`, "ok", 7000);
        this.loadLive();
      } catch (e) {
        Alpine.store("toast").error(e.message);
        if (this.importer === im) im.creating = false;
      }
    },

    // -- Update…: a new installer for the open project (phase 2) -----------------------------
    // source: choose or drop it -> inspect -> compare: its version against what is in Intune ->
    // the recipe points at it -> the Publish preview opens.
    // url: the installer to fetch right away (the version an update check found).
    startUpdate(url = null) {
      if (!this.detail || this.busy) return;
      if (this.editing && this.dirty && !confirm("Discard unsaved changes?")) return;
      this.editing = false;
      this.draft = null;
      this.cancelWizard();
      this.importer = null;
      this.cancelUpdate();
      // The link field starts with the newer version an update check found, else with the recipe's
      // download link: a "latest" link serves the next version in the same place.
      const offer = this.trackOffer;
      const link = typeof url === "string" && url ? url : null;
      this.updater = { step: "source", project: this.selected, error: null, upload: null, info: null, check: null,
                       url: link || offer?.get_url || this.detail.download?.url || "", link: null,
                       offered: offer?.get_url ? { version: offer.found.version, url: offer.get_url, where: offer.source.where } : null,
                       copy_source: false, remove_old: false, watch_feed: false, applying: false, dropActive: false };
      if (link) this.flowUrl("updater");
    },
    cancelUpdate() {
      if (this.updater?._es) this.updater._es.close();
      this.updater = null;
    },
    updateBack() { Object.assign(this.updater, { step: "source", info: null, check: null, error: null }); },
    async updateDetected(info) {
      const u = this.updater;
      try {
        const check = await api.post(`/api/macos/projects/${encodeURIComponent(u.project)}/update?dry_run=true`,
          { incoming_id: info.incoming_id });
        if (this.updater !== u) return;
        // A feed the new version names is watched from now on, unless the recipe watches another one.
        Object.assign(u, { step: "compare", info, check, copy_source: !!check.copy_default, remove_old: false,
                           watch_feed: !!check.feed && !check.feed_watched });
      } catch (e) {
        if (this.updater === u) Object.assign(u, { step: "source", error: e.message });
      }
    },
    // The comparison in words.
    get updateRelation() {
      return { newer: { label: "newer", cls: "ok" }, same: { label: "same version", cls: "warn" },
               older: { label: "older", cls: "warn" }, unknown: { label: "version not comparable", cls: "" },
             }[this.updater?.check?.relation] || { label: "", cls: "" };
    },
    get updateCurrentLabel() {
      return { intune: "In Intune now", installer: "In the project now" }[this.updater?.check?.current_from] || "So far";
    },
    // The update feed the new installer names, when the recipe doesn't watch it already.
    get updateFeedOffer() {
      const c = this.updater?.check;
      return c && c.feed && c.feed !== c.feed_watched ? c.feed : "";
    },
    // The previous installer can be deleted when it is a file of its own inside the project folder.
    get updateCanRemoveOld() {
      const c = this.updater?.check;
      if (!c || !c.old_source.exists || !c.old_source.rel) return false;
      const stays = c.uploaded || this.updater.copy_source ? `source/${c.installer}` : null;
      return c.old_source.rel !== stays;
    },
    // What comes along unchanged, so nobody has to wonder.
    get updateKept() {
      const d = this.detail;
      if (!d) return "";
      const count = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;
      const scripts = Object.values(d.scripts || {}).filter(Boolean).length;
      return [count((d.files || []).length, "added file"), count(scripts, "script"),
              count(this.assignments.length, "assignment"), "the Intune details"].join(", ");
    },
    async updateApply() {
      const u = this.updater;
      u.applying = true;
      try {
        const detail = await api.post(`/api/macos/projects/${encodeURIComponent(u.project)}/update`,
          { incoming_id: u.info.incoming_id, copy_source: !u.check.uploaded && u.copy_source,
            remove_old: this.updateCanRemoveOld && u.remove_old,
            watch_feed: !!this.updateFeedOffer && u.watch_feed });
        if (this.updater !== u) return;
        this.updater = null;
        Object.assign(this, { detail, detailError: null, iconBust: Date.now(), script: null, showYaml: false });
        this.loadProjects();
        this.loadLive();
        this.recheckUpdates();
        Alpine.store("toast").show(`${detail.source.name} is the installer now. Nothing has been changed in Intune yet.`, "ok", 7000);
        if (detail.app_id && Alpine.store("auth").configured) await this.publish();   // straight on to the preview
      } catch (e) {
        Alpine.store("toast").error(e.message);
        if (this.updater === u) u.applying = false;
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
                            groupQuery: {}, groupResults: [], groupRow: null,
                            payloadSel: { kind: "folder", path: "/Library/Preferences" }, payloadClosed: {},
                            payloadFolders: [], payloadDirs: {}, payloadOver: null, payloadDrag: null });
      this.tab = "source";
      this.tagInput = "";
      this.loadScopeTags();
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
        this.recheckUpdates();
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
      const [file] = await this.pickFiles(".dmg,.pkg,.mpkg,.zip");
      if (!file) return;
      const r = await this.uploadOne("source", file);
      if (r) this.draft.source = r.rel;
    },
    async chooseSource() {
      const path = await Alpine.store("picker").open({ title: "Choose the installer (.dmg, .pkg, .app or .zip)", accept: "installer" });
      if (path) this.draft.source = path;
    },

    // payload ------------------------------------------------------------------------------
    // What the installer itself puts on the Mac, as far as the last build or inspection found out.
    // Another installer was typed or chosen in the editor: what it contains is unknown until it is saved.
    // (A getter, not a template expression: templates are still evaluated once after the draft is gone.)
    get installerSwapped() {
      return !!(this.editing && this.draft) && String(this.draft.source).trim() !== String(this.recipe.source ?? "").trim();
    },
    get installerKnown() {
      const ins = this.detail?.installer;
      return !!ins && !!ins.known && !this.installerSwapped;
    },
    get installerItems() {
      if (!this.installerKnown) return [];
      const ins = this.detail.installer;
      if (ins.kind !== "app") return ins.items;
      // An app goes where the recipe says, so it follows the field on the Source tab.
      const dir = macosNormPath((this.editing && this.draft ? this.draft.app_install_dir : this.recipe.app_install_dir) || "/Applications");
      return dir ? [{ ...(ins.items[0] || {}), path: macosJoinPath(dir, ins.inner) }] : [];
    },
    get payloadTree() {
      if (!(this.editing && this.draft)) return macosPayloadTree([], [], []);
      return macosPayloadTree(this.installerItems, this.draft.files, [...MACOS_PAYLOAD_FOLDERS, ...this.payloadFolders]);
    },
    get payloadRows() { return macosPayloadRows(this.payloadTree, this.payloadClosed, true); },
    // Read-only view: only what is in the package, everything open.
    get payloadView() {
      const files = (this.detail?.files || []).map((f) => ({ src: f.rel || f.path, dest: f.dest, mode: f.mode }));
      return macosPayloadRows(macosPayloadTree(this.installerItems, files, []), {}, false);
    },
    payloadIcon(row, isDir) {
      if (row.type === "installer") return "📦";
      if (row.type === "folder" || isDir || row.hasChildren) return "📁";
      return "📄";
    },
    payloadIsDir(row) {
      const f = this.draft?.files[row.index];
      if (!f) return false;
      return !!this.payloadDirs[f.src] || (this.detail?.files || []).some((d) => d.is_dir && (d.rel === f.src || d.path === f.src));
    },
    payloadSelected(row) {
      const sel = this.payloadSel;
      return row.type === "file" ? sel.kind === "file" && sel.index === row.index : sel.kind !== "file" && sel.path === row.path;
    },
    payloadSelect(row) {
      this.payloadSel = row.type === "file" ? { kind: "file", index: row.index } : { kind: row.type, path: row.path };
    },
    payloadToggle(row) {
      if (this.payloadClosed[row.path]) delete this.payloadClosed[row.path];
      else this.payloadClosed[row.path] = true;
    },
    // The selected added file (the recipe entry itself, so the side panel edits it in place).
    get payloadFile() {
      const sel = this.payloadSel;
      return this.draft && sel.kind === "file" ? this.draft.files[sel.index] || null : null;
    },
    // The selected folder or installer bundle, as a row (null while a file is selected).
    get payloadFolderRow() {
      const sel = this.payloadSel;
      if (sel.kind === "file") return null;
      return this.payloadRows.find((r) => r.type !== "file" && r.path === sel.path)
        || { type: "folder", path: sel.path, name: sel.path.split("/").pop(), count: 0, hasChildren: false };
    },
    // Where new files go: the selected folder, or the folder of the selected file.
    get payloadTarget() {
      const sel = this.payloadSel;
      if (sel.kind !== "file") return sel.path;
      const dest = macosNormPath(this.payloadFile?.dest);
      return dest ? macosParentPath(dest) : "/Library/Preferences";
    },
    payloadReveal(path) {       // open every folder on the way to path
      for (let p = path; p !== "/"; p = macosParentPath(p)) delete this.payloadClosed[p];
      delete this.payloadClosed["/"];
    },
    addPayloadItem(src, name, folder, mode) {
      const target = folder || this.payloadTarget;
      this.draft.files.push({ src, dest: macosJoinPath(target, name), mode });
      this.payloadReveal(target);
      this.payloadSel = { kind: "file", index: this.draft.files.length - 1 };
    },
    async addPayloadFiles(files, folder) {
      const target = folder || this.payloadTarget;     // fixed now: the selection moves while uploads run
      for (const file of files) {
        const r = await this.uploadOne("file", file);
        if (r) this.addPayloadItem(r.rel, file.name, target, "0644");
      }
    },
    async uploadPayload() { await this.addPayloadFiles(await this.pickFiles(null, true), this.payloadTarget); },
    async choosePayload() {
      const target = this.payloadTarget;
      const path = await Alpine.store("picker").open({ title: "Add a file from this Mac (referenced, not copied)", accept: "any" });
      if (path) this.addPayloadItem(path, path.split("/").pop(), target, "0644");
    },
    async choosePayloadFolder() {
      const target = this.payloadTarget;
      const path = await Alpine.store("picker").open({ title: "Add a folder from this Mac (referenced, not copied)", accept: "folder" });
      if (!path) return;
      this.payloadDirs[path] = true;
      this.addPayloadItem(path, path.split("/").pop(), target, "");   // no mode: it would be applied to every file in it
    },
    payloadNewFolder() {
      const base = this.payloadTarget;
      const name = (prompt(`New folder in ${base}`, "") || "").trim().replace(/^\/+|\/+$/g, "");
      if (!name) return;
      const path = macosNormPath(macosJoinPath(base, name));
      if (!path) { Alpine.store("toast").error("That is not a usable folder name."); return; }
      if (!this.payloadFolders.includes(path)) this.payloadFolders.push(path);
      this.payloadReveal(path);
      this.payloadSel = { kind: "folder", path };
    },
    // A folder made here that still holds nothing can be taken away again.
    payloadFolderRemovable(row) {
      return !!row && row.type === "folder" && !row.hasChildren && this.payloadFolders.includes(row.path);
    },
    payloadRemoveFolder(row) {
      this.payloadFolders = this.payloadFolders.filter((p) => p !== row.path && !p.startsWith(row.path + "/"));
      this.payloadSel = { kind: "folder", path: macosParentPath(row.path) };
    },
    removePayload(index) {
      const dest = macosNormPath(this.draft.files[index]?.dest);
      this.draft.files.splice(index, 1);
      this.payloadDrag = null;
      this.payloadSel = { kind: "folder", path: dest ? macosParentPath(dest) : "/Library/Preferences" };
    },
    // Files from a drop. A dropped folder arrives as an empty pseudo-file: it can't be uploaded.
    droppedFiles(ev) {
      const dt = ev.dataTransfer;
      const files = [...(dt?.files || [])];
      const folders = new Set([...(dt?.items || [])]
        .filter((it) => it.kind === "file" && it.webkitGetAsEntry && it.webkitGetAsEntry()?.isDirectory)
        .map((it) => it.getAsFile()?.name));
      if (folders.size) Alpine.store("toast").show("Folders can't be dropped here: select the target folder and use “Folder from this Mac…”.", "warn", 8000);
      return files.filter((f) => !folders.has(f.name));
    },
    onDrop(ev) {              // dropped on the tab, outside the tree: into the selected folder
      this.dropActive = false;
      this.payloadOver = null;
      const files = this.droppedFiles(ev);
      if (files.length) this.addPayloadFiles(files, this.payloadTarget);
    },
    payloadDragStart(ev, row) {
      if (row.type !== "file") return;
      this.payloadDrag = row.index;
      if (ev.dataTransfer) { ev.dataTransfer.effectAllowed = "move"; ev.dataTransfer.setData("text/plain", row.path); }
    },
    // Dropped on a row: files from the Finder are added there, an added file dragged within the tree moves there.
    payloadDrop(ev, row) {
      const folder = row.type === "file" && !row.hasChildren ? macosParentPath(row.path) : row.path;
      const moving = this.payloadDrag;
      Object.assign(this, { dropActive: false, payloadOver: null, payloadDrag: null });
      const files = this.droppedFiles(ev);
      if (files.length) return this.addPayloadFiles(files, folder);
      this.movePayload(moving, folder);
    },
    movePayload(index, folder) {
      const f = index === null ? null : this.draft.files[index];
      if (!f) return;
      const from = macosNormPath(f.dest);
      if (from && (folder === from || folder.startsWith(from + "/") || macosParentPath(from) === folder)) return;   // onto itself, or no move
      f.dest = macosJoinPath(folder, (from || String(f.src)).split("/").pop());
      this.payloadReveal(folder);
      this.payloadSel = { kind: "file", index };
    },
    modeValid(m) { return !m || /^0?[0-7]{3}$/.test(m); },
    async inspectInstaller() {
      try {
        Alpine.store("console").follow(await api.post(`/api/macos/projects/${encodeURIComponent(this.selected)}/inspect`));
      } catch (e) {
        Alpine.store("toast").error(e.message);
      }
    },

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
