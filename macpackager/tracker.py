"""Watching for new versions of a project's app.

  record = check(project)        # ask the update source what the newest version is; kept in the state file
  status(project)                # that answer against what the project has now, in words and as data

The source is named in the recipe (`updates:`), one of two kinds:

  sparkle: <address>   the app's own update feed ("appcast"), which apps that update themselves with
                       Sparkle name in their Info.plist (sources.read_feed_url), so nobody has to
                       type it. The vendor's own word.
  cask: <token>        the app's entry in the Homebrew cask catalogue (formulae.brew.sh), for apps
                       without a feed. A community-maintained list, not run by the vendors: it names
                       a version and the vendor's download link, and hosts no installers. The entry
                       is found by a search of the catalogue (load_catalogue, search_casks).

A check only reads. It never changes the recipe and never publishes: a version it finds is a
link, and a link goes through Update… (or `macpackager update <project> <link>`) and the
publish preview like any other installer.

Requests carry nothing of the user: https only, redirects checked one by one, a generic
User-Agent (download._open).
"""
from __future__ import annotations

import json
import os
import re
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Iterable, List, Optional
from urllib.parse import urljoin

from .download import _open, _reason, check_url, host_of, probe, unchanged
from .project import Project
from .sources import contents_build, contents_primary
from .state import load_contents, load_download, load_state, load_update_check, save_update_check
from .update import _extends, compare_offered, compare_versions, current_build, current_package, package_number
from .util import PackagingError

FEED_MAX = 8 * 1024 * 1024               # a feed is a list of versions, not a download
SPARKLE_NS = "http://www.andymatuschak.org/xml-namespaces/sparkle"
CHECK_EVERY = 4 * 3600                   # seconds after which an answer is asked for again (due())
KIND_NAMES = {"sparkle": "update feed", "cask": "Homebrew cask catalogue"}
CASK_API = "https://formulae.brew.sh/api"        # <CASK_API>/cask/<token>.json, <CASK_API>/cask.json (all of them)
CASK_HOME = "github.com/Homebrew/homebrew-cask"  # where the catalogue is maintained
CATALOGUE_MAX = 96 * 1024 * 1024                 # the whole catalogue is about 20 MB
CATALOGUE_AGE = 24 * 3600                        # seconds a kept copy of the catalogue is used unasked
OTHER_ARCHIVES = (".tar.gz", ".tgz", ".tar.bz2", ".tbz", ".tbz2", ".tar.xz", ".txz", ".tar", ".7z")


@dataclass
class Found:
    """One version an update source offers."""
    version: str                         # as shown to people (the feed's shortVersionString, else its version)
    build: Optional[str] = None          # the feed's own version number (CFBundleVersion), which may be a build count
    url: Optional[str] = None            # the installer; None if the source's link can't be used (see `problem`)
    size: Optional[int] = None
    minimum_os: Optional[str] = None
    notes_url: Optional[str] = None
    published: Optional[str] = None      # ISO time
    signature: Optional[str] = None      # the feed's EdDSA signature of the file (not verified here)
    sha256: Optional[str] = None         # the checksum the catalogue lists for the file, if it lists one
    problem: Optional[str] = None        # why `url` is missing
    notes: List[str] = field(default_factory=list)   # what the source says that bears on taking this version

    def to_dict(self) -> dict:
        return asdict(self)


# ---------------------------------------------------------------- reading a feed

def _get(url: str, what: str, session=None, limit: int = FEED_MAX, headers: Optional[dict] = None) -> tuple:
    """(status, body, response headers) of a GET; the body is read for 200 only, up to `limit` bytes."""
    import requests
    host = host_of(url)
    response = _open(url, "GET", session, headers)
    try:
        if response.status_code != 200:
            return response.status_code, b"", dict(response.headers)
        chunks, size = [], 0
        try:
            for chunk in response.iter_content(256 * 1024):
                chunks.append(chunk)
                size += len(chunk)
                if size > limit:
                    raise PackagingError(f"{what} at {host} is larger than {limit // (1024 * 1024)} MB: not read")
        except requests.exceptions.RequestException as exc:
            raise PackagingError(f"{what} at {host} could not be read: {_reason(exc)}") from None
        return 200, b"".join(chunks), dict(response.headers)
    finally:
        response.close()


def fetch_feed(url: str, session=None) -> bytes:
    """The feed's text. Raises PackagingError if it can't be had."""
    status, data, _ = _get(url, "the update feed", session)
    if status != 200:
        raise PackagingError(f"{host_of(url)} answered {status} for the update feed")
    return data


def _text(elem, *names) -> Optional[str]:
    for name in names:
        child = elem.find(name)
        if child is not None and (child.text or "").strip():
            return child.text.strip()
    return None


def _link(base: str, value: Optional[str]) -> Optional[str]:
    """A link from the feed, made absolute; None unless it is one this tool would open."""
    if not value:
        return None
    try:
        return check_url(urljoin(base, value.strip()))
    except (PackagingError, ValueError):
        return None


def _published(value: Optional[str]) -> Optional[str]:
    try:
        when = parsedate_to_datetime(value) if value else None
    except (TypeError, ValueError):
        return None
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when.astimezone(timezone.utc).isoformat(timespec="seconds")


def parse_appcast(data: bytes, feed_url: str) -> List[Found]:
    """The versions a Sparkle feed offers for macOS on its default channel, in the feed's order.

    Left out: entries of another channel (beta), for another system, without an installer or
    without a version. Deltas (patches from one version to the next) are no installers.
    """
    host = host_of(feed_url)
    if b"<!ENTITY" in data:              # an appcast has no use for entity definitions
        raise PackagingError(f"the update feed at {host} is not read: it defines XML entities")
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        raise PackagingError(f"{host} did not answer with an update feed (the answer is not XML)") from None
    s = "{" + SPARKLE_NS + "}"
    found: List[Found] = []
    for item in root.iter("item"):
        if _text(item, s + "channel"):
            continue
        # Direct children only: the enclosures inside <sparkle:deltas> are patches.
        enclosures = [e for e in item.findall("enclosure") if (e.get(s + "os") or "macos").lower() in ("macos", "osx")]
        if not enclosures:
            continue
        enc = enclosures[0]
        short = _text(item, s + "shortVersionString") or (enc.get(s + "shortVersionString") or "").strip() or None
        build = _text(item, s + "version") or (enc.get(s + "version") or "").strip() or None
        version = short or build
        if not version:
            continue
        raw = (enc.get("url") or "").strip()
        url = _link(feed_url, raw)
        problem = None
        if not url:
            problem = ("the feed names no installer for this version" if not raw else
                       f"the feed's link for this version is not an https link ({host_of(urljoin(feed_url, raw)) or 'unreadable'})")
        length = (enc.get("length") or "").strip()
        found.append(Found(
            version=version[:80], build=build[:80] if build else None, url=url,
            size=int(length) if length.isdigit() and int(length) > 0 else None,
            minimum_os=_text(item, s + "minimumSystemVersion"),
            notes_url=_link(feed_url, _text(item, s + "releaseNotesLink", s + "fullReleaseNotesLink")),
            published=_published(_text(item, "pubDate")),
            signature=(enc.get(s + "edSignature") or "").strip() or None, problem=problem))
    if not found and root.tag.lower() not in ("rss", "feed") and root.find("channel") is None:
        raise PackagingError(f"{host} did not answer with an update feed (it is another kind of XML)")
    return found


def _numbers(value: Optional[str]) -> list:
    return [int(n) for n in re.findall(r"\d+", value or "")]


def newest(items: List[Found]) -> Optional[Found]:
    """The highest version, by the numbers in it; among equals, the higher build. Feeds don't
    promise an order."""
    best = None
    for item in items:
        if best is None:
            best = item
            continue
        order = compare_versions(item.version, best.version)
        if order == 1 or (order != -1 and _numbers(item.build) > _numbers(best.build)):
            best = item
    return best


# ---------------------------------------------------------------- the Homebrew cask catalogue

def _macos_minimum(cask: dict) -> Optional[str]:
    """'14' from depends_on: {macos: {'>=': ['14']}}."""
    macos = (cask.get("depends_on") or {}).get("macos")
    value = macos.get(">=") if isinstance(macos, dict) else None
    if isinstance(value, list):
        value = value[0] if value else None
    return str(value) if value and re.fullmatch(r"\d+(\.\d+)*", str(value)) else None


def parse_cask(cask: dict, token: str) -> Found:
    """What one catalogue entry offers. Its main link is the installer for Macs with Apple silicon
    on the current macOS; installers for other Macs are listed apart (`variations`)."""
    raw = str(cask.get("version") or "").strip()
    if not raw or raw == "latest":
        raise PackagingError(f"the catalogue's entry '{token}' names no version"
                             + (" (it only says \"latest\")" if raw else "") + ": new versions can't be told by it")
    version, _, build = raw.partition(",")          # "6.0,9001": the version people see, then the vendor's build
    link = str(cask.get("url") or "").strip()
    url = _link(CASK_API, link) if link else None
    problem = None
    if not url:
        problem = ("the catalogue names no installer for this version" if not link else
                   f"the catalogue's link for this version is not an https link ({host_of(link) or 'unreadable'})")
    sha = str(cask.get("sha256") or "").strip().lower()
    notes = []
    for word, reason in (("disabled", cask.get("disable_reason")), ("deprecated", cask.get("deprecation_reason"))):
        if cask.get(word):
            notes.append(f"the catalogue marks its entry '{token}' as {word}" + (f" ({str(reason)[:80]})" if reason else "")
                         + ": it may not be kept up to date any more")
            break
    variations = cask.get("variations") if isinstance(cask.get("variations"), dict) else {}
    intel = sorted({str(v["url"]) for k, v in variations.items()
                    if isinstance(v, dict) and v.get("url") and not str(k).startswith("arm64_")} - {link})
    if url and intel:
        notes.append("the catalogue's link is the installer for Macs with Apple silicon; for Intel Macs it lists "
                     "another one: check which one fits your Macs")
    return Found(version=version.strip()[:80], build=build.strip()[:80] or None, url=url, minimum_os=_macos_minimum(cask),
                 notes_url=_link(CASK_API, f"{CASK_API.rsplit('/api', 1)[0]}/cask/{token}"),
                 sha256=sha if re.fullmatch(r"[0-9a-f]{64}", sha) else None, problem=problem, notes=notes)


def fetch_cask(token: str, session=None) -> Found:
    """Ask the catalogue for one entry."""
    url = f"{CASK_API}/cask/{token}.json"
    status, data, _ = _get(url, "the catalogue's entry", session)
    if status == 404:
        raise PackagingError(f"the Homebrew cask catalogue has no entry '{token}' (any more)")
    if status != 200:
        raise PackagingError(f"{host_of(url)} answered {status} for the catalogue's entry '{token}'")
    try:
        cask = json.loads(data)
    except ValueError:
        cask = None
    if not isinstance(cask, dict):
        raise PackagingError(f"{host_of(url)} did not answer with a catalogue entry for '{token}'")
    return parse_cask(cask, token)


def cache_dir() -> Path:
    """Where the copy of the catalogue is kept: next to the config file (never in a project)."""
    from .config import CONFIG_PATH
    return Path(os.environ.get("MACPKG_CONFIG") or CONFIG_PATH).parent / "cache"


def _strings(node) -> Iterable[str]:
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for value in node.values():
            yield from _strings(value)
    elif isinstance(node, list):
        for value in node:
            yield from _strings(value)


def _slim(cask: dict) -> Optional[dict]:
    """What the search needs of one entry (the whole catalogue is 20 MB, most of it not about this)."""
    token = cask.get("token")
    artifacts = cask.get("artifacts") if isinstance(cask.get("artifacts"), list) else []
    if not isinstance(token, str) or any(isinstance(a, dict) and "font" in a for a in artifacts):
        return None
    apps, quits, hay = [], [], []
    for artifact in artifacts:
        if not isinstance(artifact, dict):
            continue
        for kind in ("app", "pkg", "suite"):
            apps += [str(a).rsplit("/", 1)[-1] for a in artifact.get(kind) or [] if isinstance(a, str)]
        for step in artifact.get("uninstall") or []:
            if isinstance(step, dict):
                quits += [q for q in _strings(step.get("quit")) ] + [q for q in _strings(step.get("pkgutil"))]
        if "uninstall" in artifact or "zap" in artifact:
            hay += list(_strings(artifact))
    names = [n for n in cask.get("name") or [] if isinstance(n, str)] if isinstance(cask.get("name"), list) else []
    return {"token": token, "names": names[:4], "desc": str(cask.get("desc") or "")[:160],
            "homepage": str(cask.get("homepage") or "")[:200], "version": str(cask.get("version") or "").split(",")[0][:60],
            "apps": apps[:8], "ids": sorted({q.lower() for q in quits})[:12],
            "hay": "\n".join(hay).lower()[:4000], "gone": bool(cask.get("disabled") or cask.get("deprecated"))}


def load_catalogue(folder: Optional[Path] = None, session=None, max_age: int = CATALOGUE_AGE) -> dict:
    """The catalogue, slimmed for searching: {"at", "etag", "casks": [...], "stale": why or None}.

    A copy is kept (cache_dir()) and used for `max_age` seconds; after that the catalogue is asked
    whether it changed (ETag) and fetched again only if it did. If it can't be reached, a copy that
    is there is used and `stale` says why; without one, PackagingError.
    """
    folder = folder or cache_dir()
    path = folder / "casks.json"
    kept = None
    try:
        kept = json.loads(path.read_text())
        if not isinstance(kept, dict) or not isinstance(kept.get("casks"), list) or kept.get("api") != CASK_API:
            kept = None
    except (OSError, ValueError):
        kept = None
    if kept:
        try:
            age = (datetime.now(timezone.utc) - datetime.fromisoformat(kept["at"])).total_seconds()
        except (KeyError, TypeError, ValueError):
            age = None
        if age is not None and 0 <= age < max_age:
            return {**kept, "stale": None}
    url = f"{CASK_API}/cask.json"
    try:
        headers = {"If-None-Match": kept["etag"]} if kept and kept.get("etag") else None
        status, data, answer = _get(url, "the Homebrew cask catalogue", session, CATALOGUE_MAX, headers)
        if status == 304 and kept:
            fresh = {**kept, "at": _now()}
        elif status != 200:
            raise PackagingError(f"{host_of(url)} answered {status} for the Homebrew cask catalogue")
        else:
            try:
                casks = json.loads(data)
            except ValueError:
                casks = None
            if not isinstance(casks, list):
                raise PackagingError(f"{host_of(url)} did not answer with the Homebrew cask catalogue")
            slim = [c for c in (_slim(c) for c in casks if isinstance(c, dict)) if c]
            etag = next((v for k, v in answer.items() if k.lower() == "etag"), None)
            fresh = {"api": CASK_API, "at": _now(), "etag": etag, "casks": slim}
    except PackagingError as exc:
        if kept:
            return {**kept, "stale": str(exc)}
        raise
    try:
        folder.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"casks.json.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(fresh))
        os.replace(tmp, path)
    except OSError:
        pass                              # no copy kept: the next search fetches it again
    return {**fresh, "stale": None}


def _fold(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value or "").lower())


def search_terms(project: Project) -> dict:
    """What is known of the project's app, to look it up by: its file name, bundle id and names."""
    contents = load_contents(project) or {}
    apps, ids = [], []
    for item in contents.get("items") or []:
        if str(item.get("path", "")).endswith(".app"):
            apps.append(str(item["path"]).rsplit("/", 1)[-1])
            if item.get("bundle_id"):
                ids.append(str(item["bundle_id"]))
    if contents.get("kind") == "app" and contents.get("inner"):
        apps.append(str(contents["inner"]))
    uploaded = load_state(project).get("bundle_id")        # what the package in Intune is detected by
    if uploaded:
        ids.append(str(uploaded))
    names = [project.name] + ([project.intune.display_name] if project.intune else [])
    return {"apps": sorted(set(apps)), "ids": sorted(set(ids)), "names": sorted({n for n in names if n})}


def search_casks(casks: List[dict], text: str = "", apps: Iterable[str] = (), ids: Iterable[str] = (),
                 names: Iterable[str] = (), limit: int = 8) -> List[dict]:
    """Catalogue entries that look like the app, best first. Each: the entry's token, names,
    description, homepage, version, `why` (what matched, in words) and `score`.

    The app's file name and its bundle id are what tell: a name alone is a weak sign (many apps
    share one), and what was typed only narrows the list."""
    apps = {a.lower() for a in apps if a}
    ids = [i.lower() for i in ids if i]
    folded = {_fold(n) for n in names if _fold(n)}
    typed = _fold(text)
    out = []
    for c in casks:
        score, why = 0, []
        hit = [a for a in c.get("apps") or [] if a.lower() in apps]
        if hit:
            score, why = score + 80, why + [f"installs {hit[0]}"]
        if any(i in (c.get("ids") or []) for i in ids):
            score, why = score + 100, why + [f"names {next(i for i in ids if i in c['ids'])}"]
        elif any(re.search(rf"(?<![a-z0-9.-]){re.escape(i)}(?![a-z0-9-])", c.get("hay") or "") for i in ids):
            score, why = score + 40, why + ["mentions the app's bundle id"]
        own = {_fold(n) for n in c.get("names") or []} | {_fold(c["token"])}
        if folded & own:
            score, why = score + 30, why + ["same name"]
        if typed:
            if typed == _fold(c["token"]) or typed in {_fold(n) for n in c.get("names") or []}:
                score += 60
            elif typed in _fold(c["token"]) or any(typed in _fold(n) for n in c.get("names") or []):
                score += 20
            elif score:
                continue                  # something was typed, and this entry is not it
        if score <= 0:
            continue
        out.append({"token": c["token"], "names": c.get("names") or [], "desc": c.get("desc") or "",
                    "homepage": c.get("homepage") or "", "version": c.get("version") or "",
                    "gone": bool(c.get("gone")), "why": why, "score": score})
    # among equals: entries that are still kept up first, then the plainest name ("google-chrome"
    # before "chrome-remote-desktop-host")
    out.sort(key=lambda r: (-r["score"], r["gone"], len(r["token"]), r["token"]))
    return out[:limit]


# ---------------------------------------------------------------- asking, and what the answer means

def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _same_source(project: Project, record: Optional[dict]) -> bool:
    source = project.updates
    return bool(source and record and record.get("kind") == source.kind and record.get("ref") == source.ref)


def check(project: Project, session=None) -> dict:
    """Ask the project's update source for its newest version and keep the answer (state file).

    Never raises for a source that can't be read: the record then holds `error`, and the version
    that was found the time before, if there was one. Raises if the recipe names no source.
    """
    source = project.updates
    if not source:
        raise PackagingError("the recipe names no update source (updates:)")
    record = {"at": _now(), "kind": source.kind, "ref": source.ref, "found": None, "found_at": None, "error": None}
    try:
        if source.kind == "cask":
            best = fetch_cask(source.ref, session)
        else:
            best = newest(parse_appcast(fetch_feed(source.ref, session), source.ref))
            if best is None:
                raise PackagingError(f"the update feed at {host_of(source.ref)} lists no version with an installer for macOS")
        record.update(found=best.to_dict(), found_at=record["at"])
    except PackagingError as exc:
        record["error"] = str(exc)
        last = load_update_check(project)
        if _same_source(project, last) and last.get("found"):
            record.update(found=last["found"], found_at=last.get("found_at") or last.get("at"))
    link = project.download_url
    if source.kind == "cask" and link and (load_download(project) or {}).get("url") == link:
        # "Get" would fetch the recipe's own link (status): what it serves now tells, without a
        # download, whether that is the file the project has (_has_the_file).
        try:
            record["link"] = {"url": link, **probe(link, session)}
        except PackagingError:
            pass                          # not known this time
    try:
        save_update_check(project, record)
    except OSError:
        pass                              # the answer still counts for this call
    return record


def due(project: Project, every: int = CHECK_EVERY) -> bool:
    """Is it time to ask again? True for a project with a source that was never asked, whose
    source changed, or whose answer is older than `every` seconds."""
    if not project.updates:
        return False
    record = load_update_check(project)
    if not _same_source(project, record):
        return True
    try:
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(record["at"])).total_seconds()
    except (TypeError, ValueError):
        return True
    return age < 0 or age >= every


def _why_unknown(project: Project, current: Optional[str]) -> str:
    """Why the offered version could not be compared (status: `unknown`)."""
    if current or load_contents(project) is not None:
        return "not_comparable"           # also an inspected installer that names no version
    try:
        return "not_inspected" if project.source.exists() else "no_installer"
    except OSError:
        return "no_installer"


def _year_numbered(version: Optional[str]) -> bool:
    """'2026.2' rather than '12.1': a version that starts with its year."""
    numbers = _numbers(version)
    return bool(numbers) and 1990 <= numbers[0] <= 2100


def _has_the_file(project: Project, record: dict, out: dict) -> tuple:
    """Is the project's installer the very file "Get" would fetch (out["get_url"])? (True, False or
    None, the record of its download). None: that can't be told without a download.

    The recipe's own link: by what it served when the check asked it (record["link"]). A link of
    the source, which belongs to one version: yes if the installer was downloaded from it and is
    the file the source describes (its checksum, else its size)."""
    last = load_download(project)
    if not last or not out["get_url"] or last.get("url") != out["get_url"]:
        return None, None
    try:                                   # the download on record has to be the installer of today
        if last.get("name") != project.source.name or project.source.stat().st_size != last.get("size"):
            return None, None
    except OSError:
        return None, None
    if out["get_from"] == "recipe":
        link = record.get("link")
        if not isinstance(link, dict) or link.get("url") != out["get_url"]:
            return None, last
        return unchanged(link, last), last
    found = out["found"]
    if found.get("sha256"):
        return (True if found["sha256"] == last.get("sha256") else None), last
    return (True if found.get("size") and found["size"] == last.get("size") else None), last


def status(project: Project, record: Optional[dict] = None) -> Optional[dict]:
    """What is known about a newer version, from the last check (no network). None: the recipe
    names no update source.

    state:
      unchecked   the source was not asked yet
      error       it could not be read, and no earlier answer is on record
      available   it offers a newer version than the one in Intune (or, before the first publish,
                  than the project's installer)
      staged      that newer version is the project's installer already; it only wants publishing
      current     nothing newer
      unknown     the versions can't be compared. `unknown` says why:
                    no_installer    the project has no installer and nothing published: there is
                                    nothing to compare with, so what is offered can be fetched
                                    ("Get", `update`) like an offer
                    not_inspected   its installer was not looked at yet: an inspection tells
                    not_comparable  two versions, and their numbers don't say which is newer
    A version the source names in a longer form than the app shows is compared with the app's
    build number (update.compare_offered).
    A version that is only the installer package's own number (update.package_number) is not
    taken at its word for "available": see _distrust.
    The comparison is made now, against what the project has now: after an update was published,
    the same record reads "current".
    """
    source = project.updates
    if not source:
        return None
    if record is None:
        record = load_update_check(project)
    if not _same_source(project, record):
        record = None
    current, _, where = current_package(project)
    cask = source.kind == "cask"
    host = host_of(CASK_API) if cask else host_of(source.ref)
    out = {"source": {"kind": source.kind, "ref": source.ref, "host": host,
                      "label": KIND_NAMES.get(source.kind, source.kind),
                      # by what it is called on screen, and where a version "was found"
                      "name": source.ref if cask else host,
                      "where": f"in the Homebrew cask catalogue ({source.ref})" if cask else f"at {host}"},
           "checked": record.get("at") if record else None,
           "error": record.get("error") if record else None,
           "found": None, "found_at": None, "current_version": current, "current_from": where,
           # get_url: the installer "Get <version>" fetches. The catalogue's link is a pointer kept by
           # volunteers; a download link the recipe names itself is the user's own choice and wins.
           "get_url": None, "get_from": None,
           "state": "unchecked", "unknown": None, "notes": []}
    found = record.get("found") if record else None
    if not isinstance(found, dict) or not found.get("version"):
        if out["error"]:
            out["state"] = "error"
        return out
    out.update(found=found, found_at=record.get("found_at") or record.get("at"))
    # Against the app's build number where the source names the version in its long form
    # (update.compare_offered): 8.38.26343.13002 is not newer than a Rhino that shows 8.38.
    offered = str(found["version"])
    order = compare_offered(offered, current, lambda: current_build(project))
    if order is None:
        out["state"], out["unknown"] = "unknown", _why_unknown(project, current)
        if out["unknown"] == "not_inspected":
            out["notes"].append(f"the project's installer ({project.source.name}) was not inspected yet, so its version is "
                                "not known: inspect it (Source, Inspect the installer; `macpackager update` does it itself)")
    elif order <= 0:
        out["state"] = "current"
    else:
        contents = load_contents(project)
        own = contents_primary(contents)[1]
        own_build, looked = contents_build(contents)
        staged = where == "intune" and own and compare_offered(offered, own, own_build) in (0, -1)
        out["state"] = "staged" if staged else "available"
        if not staged and contents and not looked and _extends(offered, own):
            # the installer was looked at before build numbers were kept
            out["notes"].append(f"{offered} may be the long form of the version the project's installer shows ({own}): "
                                "inspect the installer again (Source, Inspect the installer) to tell them apart")
    if cask and project.download_url:
        out.update(get_url=project.download_url, get_from="recipe")
    elif found.get("url"):
        out.update(get_url=found["url"], get_from=source.kind)
    doubt = _distrust(project, record, out) if out["state"] == "available" and package_number(project) else None
    if out["state"] == "available" or out["unknown"] == "no_installer":     # what bears on fetching it
        if out["get_from"] == "recipe":
            out["notes"].append(f"the installer is fetched from the recipe's own download link ({host_of(project.download_url)}), "
                                "not from the link the catalogue lists")
        elif found.get("problem"):
            out["notes"].append(f"{found['problem']}: get the installer from the vendor and choose it in Update…")
        elif str(found.get("url") or "").split("?")[0].lower().endswith(OTHER_ARCHIVES):
            out["notes"].append("this version is offered as an archive that can't be opened here (only .zip "
                                "can): download it, unpack it and choose the app in Update…")
        if out["get_from"] != "recipe":
            out["notes"] += [str(n) for n in found.get("notes") or []]
        recipe_os = project.intune.minimum_os if project.intune else None
        if found.get("minimum_os") and recipe_os and compare_versions(str(found["minimum_os"]), recipe_os) == 1:
            out["notes"].append(f"version {found['version']} needs macOS {found['minimum_os']} or later; the recipe's "
                                f"minimum is {recipe_os} (Intune, Minimum OS)")
        if doubt:
            out["notes"].append(doubt)
    return out


def _distrust(project: Project, record: dict, out: dict) -> Optional[str]:
    """A newer version seems to be offered, but the project's version is the installer package's
    own number, not an app's: say what can be said without taking that number at its word.

    The project has the file "Get" would fetch: current (there is nothing to get, and the offer
    would never go away). The recipe's link serves another file by now: the offer stands. Neither
    is known, and the source counts by years where the package doesn't (or the other way round):
    unknown. Otherwise the offer stands. Returns a note for an offer that stands."""
    found, current = str(out["found"]["version"]), out["current_version"]
    where = "in Intune" if out["current_from"] == "intune" else "of the project"
    number = (f"the version {where} ({current}) is the installer package's own number, not the app's: no app was "
              "found in the installer")
    same, have = _has_the_file(project, record, out)
    if same:
        out["state"], out["same_file"] = "current", True
        link = (f"the recipe's download link ({host_of(out['get_url'])}) still serves" if out["get_from"] == "recipe"
                else f"the link for {found} serves")
        out["notes"] += [f"{link} the file the project has ({have.get('name')}, downloaded "
                         f"{str(have.get('at', ''))[:10]}): there is nothing new to get",
                         f"{number}, so it can't be compared with {found}"]
    elif same is False:
        return (f"{number}, so it can't be compared with {found}; but the recipe's download link serves another file "
                "than the project has")
    elif _year_numbered(found) != _year_numbered(current):
        out["state"] = "unknown"
        out["notes"].append(f"{number}, and it is numbered in another way than {found}: which is newer can't be told. "
                            "Compare them yourself; a newer installer can be chosen in Update…")
    else:
        return f"{number}, so {found} need not be newer"
    return None


def summary(st: Optional[dict]) -> str:
    """status() in one line, for the command line and logs."""
    if st is None:
        return "not watched (the recipe names no update source)"
    where = {"intune": "in Intune", "installer": "in the project"}.get(st["current_from"], "")
    have = f"{st['current_version']} {where}".strip() if st["current_version"] else "version unknown"
    host = st["source"]["host"] if st["source"]["kind"] != "cask" else f"the Homebrew cask catalogue ({st['source']['ref']})"
    found = (st["found"] or {}).get("version")
    text = {
        "unchecked": f"{have}; {host} was not asked yet",
        "error": f"{have}; {host} could not be asked: {st['error']}",
        "available": f"{found} available ({have}), found {st['source']['where']}",
        "staged": f"{found} is in the project and not published yet ({have})",
        "current": (f"nothing new to get: the project has the file that is offered ({have}); {host} names {found}"
                    if st.get("same_file") else f"up to date: {have}, {host} offers {found}"),
        "unknown": {"no_installer": f"{host} offers {found}; the project has no installer yet, and nothing in Intune to "
                                    "compare it with",
                    "not_inspected": f"{host} offers {found}; the project's installer was not inspected yet, so its "
                                     "version is not known",
                    }.get(st.get("unknown"), f"{host} offers {found}; {have}: can't tell which is newer"),
    }[st["state"]]
    if st["error"] and st["state"] != "error":
        text += f" (the last check failed: {st['error']}; this is the answer of {str(st['found_at'])[:10]})"
    return text
