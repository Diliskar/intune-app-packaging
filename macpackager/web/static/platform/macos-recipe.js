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
