// Pure conversion between a macOS recipe (plain data from the API) and the edit form's draft.
// No DOM / Alpine here, so it can be tested with JavaScriptCore (tests/test_web_js.py).
//
// Rule: opening and saving an unchanged recipe must not change recipe.yaml. So optional
// keys are only written when they have a value, or when the original recipe had them.
"use strict";

const MACOS_INTUNE_OPTIONAL = ["appId", "icon", "preInstallScript", "postInstallScript", "developer", "owner",
  "notes", "informationUrl", "privacyUrl", "minimumOS"];

function macosClone(o) { return o == null ? o : JSON.parse(JSON.stringify(o)); }

function macosDraftFromRecipe(recipe) {
  const r = macosClone(recipe || {});
  const intune = r.intune || {};
  const signing = r.signing || {};
  return {
    name: r.name ?? "",
    source: r.source ?? "",
    identifier: r.identifier ?? "",
    version: r.version ?? "",
    app_install_dir: r.app_install_dir ?? "",
    updates_sparkle: (r.updates || {}).sparkle ?? "",      // the app's update feed that is watched
    files: (r.files || []).map((f) => ({ src: f.src ?? "", dest: f.dest ?? "", mode: f.mode ?? "" })),
    scripts: { preinstall: (r.scripts || {}).preinstall ?? "", postinstall: (r.scripts || {}).postinstall ?? "" },
    signing: {
      enabled: signing.enabled === true ? "true" : signing.enabled === false ? "false" : "",
      identity: signing.identity ?? "",
    },
    intune: {
      displayName: intune.displayName ?? "",
      publisher: intune.publisher ?? "",
      description: intune.description ?? "",
      ignoreVersionDetection: !!intune.ignoreVersionDetection,
      ...Object.fromEntries(MACOS_INTUNE_OPTIONAL.map((k) => [k, intune[k] ?? ""])),
      scopeTags: [].concat(intune.scopeTags ?? []).map(String),
      assignments: (intune.assignments || []).map((a) => ({
        intent: a.intent || "required",
        group: a.group ?? a.target ?? "",
        exclude: !!a.exclude,
        _hadExclude: "exclude" in a,
        _key: "group" in a || !("target" in a) ? "group" : "target",
      })),
    },
  };
}

// draft -> plain recipe for PUT /api/macos/projects/{name}. `original` is the recipe as loaded.
function macosRecipeFromDraft(draft, original) {
  const orig = original || {};
  const origIntune = orig.intune || {};
  const has = (o, k) => o != null && Object.prototype.hasOwnProperty.call(o, k);
  const str = (v) => (v == null ? "" : String(v).trim());

  // Start from the original so keys this form doesn't know about survive.
  const out = macosClone(orig);
  const setOpt = (obj, key, value) => {
    if (value === "" || value == null) delete obj[key];
    else obj[key] = value;
  };

  out.name = str(draft.name);
  out.source = str(draft.source);
  out.identifier = str(draft.identifier);
  setOpt(out, "version", str(draft.version));
  setOpt(out, "app_install_dir", str(draft.app_install_dir));

  // Where new versions are looked for. A bare `updates:` in the file stays as it is.
  const updates = { ...(orig.updates || {}) };
  setOpt(updates, "sparkle", str(draft.updates_sparkle));
  if (Object.keys(updates).length) out.updates = updates;
  else if (has(orig, "updates") && orig.updates == null) out.updates = orig.updates;
  else delete out.updates;

  const files = draft.files
    .filter((f) => str(f.src) || str(f.dest))
    .map((f) => {
      const item = { src: str(f.src), dest: str(f.dest) };
      if (str(f.mode)) item.mode = str(f.mode);
      return item;
    });
  out.files = files.length || has(orig, "files") ? files : undefined;
  if (out.files === undefined) delete out.files;

  const scripts = { ...(orig.scripts || {}) };
  setOpt(scripts, "preinstall", str(draft.scripts.preinstall));
  setOpt(scripts, "postinstall", str(draft.scripts.postinstall));
  if (Object.keys(scripts).length) out.scripts = scripts;
  else if (has(orig, "scripts")) out.scripts = orig.scripts && Object.keys(orig.scripts).length ? {} : orig.scripts;
  else delete out.scripts;

  const signing = { ...(orig.signing || {}) };
  setOpt(signing, "enabled", draft.signing.enabled === "" ? null : draft.signing.enabled === "true");
  setOpt(signing, "identity", str(draft.signing.identity));
  if (Object.keys(signing).length) out.signing = signing;
  else delete out.signing;

  const intune = { ...origIntune };
  intune.displayName = str(draft.intune.displayName);
  intune.publisher = str(draft.intune.publisher);
  intune.description = String(draft.intune.description ?? "").trim();
  for (const k of ["displayName", "publisher", "description"]) {
    if (!intune[k] && !has(origIntune, k)) delete intune[k];
  }
  if (draft.intune.ignoreVersionDetection || has(origIntune, "ignoreVersionDetection")) {
    intune.ignoreVersionDetection = !!draft.intune.ignoreVersionDetection;
  }
  for (const k of MACOS_INTUNE_OPTIONAL) setOpt(intune, k, str(draft.intune[k]));
  // Without tags the key goes, and Publish leaves the app's alone. An empty one in the file stays as it is.
  const tags = draft.intune.scopeTags.map(str).filter(Boolean);
  if (tags.length) intune.scopeTags = tags;
  else if ([].concat(origIntune.scopeTags ?? []).length) delete intune.scopeTags;
  const assignments = draft.intune.assignments
    .filter((a) => str(a.group))
    .map((a) => {
      const item = { intent: a.intent, [a._key || "group"]: str(a.group) };
      if (a.exclude) item.exclude = true;
      else if (a._hadExclude) item.exclude = false;
      return item;
    });
  if (assignments.length || has(origIntune, "assignments")) intune.assignments = assignments;
  out.intune = intune;
  return out;
}

// -- payload tree ------------------------------------------------------------------------
// The Payload tab shows the target Mac's filesystem: what the installer puts there (context)
// and the files the recipe adds, each in its folder. The recipe stays a flat list of
// {src, dest, mode}; the tree is only a view of it, rebuilt from the list every time.

// Folders worth offering as a place to drop files even while they are empty.
const MACOS_PAYLOAD_FOLDERS = ["/Applications", "/Library/Application Support", "/Library/LaunchAgents",
  "/Library/LaunchDaemons", "/Library/Preferences"];

// "/Library//Preferences/" -> "/Library/Preferences"; null for anything that is not an absolute path.
function macosNormPath(p) {
  const s = String(p ?? "").trim();
  if (!s.startsWith("/")) return null;
  const parts = s.split("/").filter((x) => x && x !== ".");
  if (parts.includes("..")) return null;
  return "/" + parts.join("/");
}

function macosParentPath(path) {
  const cut = path.lastIndexOf("/");
  return cut <= 0 ? "/" : path.slice(0, cut);
}

function macosJoinPath(folder, name) {
  return `${folder === "/" ? "" : folder.replace(/\/+$/, "")}/${name}`;
}

// installer: [{path, bundle_id, version}]   bundles the installer itself installs
// files:     [{src, dest, mode}]            the recipe's added files; a node's `index` is its position here
// folders:   [path]                         folders to show although nothing is in them yet
// Returns {root, unplaced}. Nodes: {name, path, type: "folder" | "installer" | "file", children, count}
// plus `index`/`duplicate` for files and `bundle_id`/`version` for installer bundles. `count` is the
// number of added files at or below the node. `unplaced` lists files without a usable destination.
function macosPayloadTree(installer, files, folders) {
  const root = { name: "/", path: "/", type: "folder", children: [], count: 0 };
  const byPath = { "/": root };
  const ensure = (path) => {
    if (byPath[path]) return byPath[path];
    const parent = ensure(macosParentPath(path));
    const node = { name: path.slice(path.lastIndexOf("/") + 1), path, type: "folder", children: [], count: 0 };
    parent.children.push(node);
    byPath[path] = node;
    return node;
  };
  for (const f of folders || []) {
    const path = macosNormPath(f);
    if (path) ensure(path);
  }
  for (const item of installer || []) {
    const path = macosNormPath(item.path);
    if (path && path !== "/") Object.assign(ensure(path), { type: "installer", bundle_id: item.bundle_id, version: item.version });
  }
  const unplaced = [];
  (files || []).forEach((f, index) => {
    const path = macosNormPath(f.dest);
    if (!path || path === "/") {
      unplaced.push({ index, name: String(f.src || "").split("/").pop() || "(no source)" });
      return;
    }
    const taken = byPath[path];
    if (taken && taken.type === "file") {       // two entries for one destination: show both, flag both
      taken.duplicate = true;
      ensure(macosParentPath(path)).children.push({ name: taken.name, path, type: "file", index, duplicate: true, children: [], count: 0 });
      return;
    }
    // An added folder can hold further added files, and may sit where the installer puts a bundle.
    Object.assign(ensure(path), { type: "file", index, replaces: taken ? taken.type === "installer" : false });
  });
  const finish = (node) => {
    node.children.sort((a, b) => a.name.localeCompare(b.name, undefined, { sensitivity: "base" }) || (a.index ?? 0) - (b.index ?? 0));
    node.count = (node.type === "file" ? 1 : 0) + node.children.reduce((n, c) => n + finish(c), 0);
    return node.count;
  };
  finish(root);
  return { root, unplaced };
}

// The tree as the list of rows to draw: children of a closed node are left out.
// closed: {path: true}. withRoot: include the "/" row itself.
function macosPayloadRows(tree, closed, withRoot) {
  const rows = [];
  const walk = (node, depth) => {
    const open = !(closed || {})[node.path];
    rows.push({ key: node.type === "file" ? `f${node.index}` : `d${node.path}`, name: node.name, path: node.path,
                type: node.type, index: node.index ?? null, depth, open, hasChildren: node.children.length > 0,
                count: node.count, duplicate: !!node.duplicate, replaces: !!node.replaces,
                bundle_id: node.bundle_id || null, version: node.version || null });
    if (open) for (const child of node.children) walk(child, depth + 1);
  };
  if (withRoot) walk(tree.root, 0);
  else for (const child of tree.root.children) walk(child, 0);
  return rows;
}

const MACOS_SCRIPT_SLOTS = [
  { key: "preinstall", label: "pkg preinstall", runner: "macOS Installer", file: "scripts/preinstall.sh", where: "scripts" },
  { key: "postinstall", label: "pkg postinstall", runner: "macOS Installer", file: "scripts/postinstall.sh", where: "scripts" },
  { key: "preInstallScript", label: "Intune pre-install", runner: "Intune agent", file: "scripts/intune-pre.sh", where: "intune" },
  { key: "postInstallScript", label: "Intune post-install", runner: "Intune agent", file: "scripts/intune-post.sh", where: "intune" },
];

const MACOS_SCRIPT_TEMPLATES = {
  scripts: "#!/bin/sh\n# Run by macOS Installer as root.\n# $1 = package path, $2 = install location, $3 = target volume\n\nexit 0\n",
  intune: "#!/bin/zsh\n# Run by the Intune agent as root, around the package install.\n\nexit 0\n",
};
