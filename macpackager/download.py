"""An installer from a link instead of a file on this Mac.

  got = fetch(url, folder, reporter)      # the .dmg, .pkg or .zip, in `folder`
  got.record()                            # what the project's state keeps about it
  unchanged(probe(url), record)           # does the link still serve that file? (no download)

The file is then an installer like any other: inspected, compared and built as before. The link
goes into the recipe (`download: url:`), so the next version can be fetched from the same place.

Only https is accepted, also for every redirect on the way: the file ends up on every Mac the
app is assigned to. Who signed it is read when it is inspected (sources.read_signer).
"""
from __future__ import annotations

import hashlib
import os
import re
import tempfile
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import unquote, urljoin, urlsplit

from . import __version__
from .events import ProgressLike, as_reporter
from .util import PackagingError

SUFFIXES = (".dmg", ".pkg", ".mpkg", ".zip")
TIMEOUT = (15, 60)                      # connect, read (between two chunks)
CHUNK = 1024 * 1024
USER_AGENT = f"macpackager/{__version__}"
# Plain http is refused, except from this Mac itself (tests, a local mirror).
LOOPBACK = {"127.0.0.1", "localhost", "::1"}
MAX_REDIRECTS = 10


@dataclass
class Download:
    path: Path                           # the downloaded file
    url: str                             # the link as given
    final_url: str                       # where it led after redirects, without its query string
    name: str
    size: int
    sha256: str
    etag: Optional[str] = None
    last_modified: Optional[str] = None
    at: str = ""

    def record(self) -> dict:
        """What is kept about a download (state.save_download): everything but the local path."""
        d = asdict(self)
        d.pop("path")
        return d


def host_of(url: str) -> str:
    return urlsplit(str(url or "")).hostname or ""


def _bare(url: str) -> str:
    """The link without query string and fragment. Where a download ends up is often a signed,
    short-lived address (a release asset, a CDN): its signature is not for keeping or showing,
    and it would make the same file look like another one every time."""
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}{parts.path}"


def check_url(url: str) -> str:
    """The link, trimmed. Raises unless it is an https link (http only from this Mac)."""
    url = str(url or "").strip()
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError:
        parts, host = None, None
    if not parts or parts.scheme not in ("http", "https") or not host or any(c.isspace() for c in url):
        raise PackagingError(f"not a download link: {url!r} (expected https://…)")
    if parts.scheme != "https" and host not in LOOPBACK:
        raise PackagingError(f"only https links are downloaded: {parts.scheme}://{host} is not encrypted")
    if parts.username or parts.password:
        raise PackagingError("a link with a user name or password in it is not accepted: it would be saved in the recipe")
    return url


def _reason(exc: Exception) -> str:
    """A network error in words. requests puts the whole URL (query string and all) into its texts."""
    import requests
    if isinstance(exc, requests.exceptions.SSLError):
        return "the server's certificate could not be verified"
    if isinstance(exc, requests.exceptions.Timeout):
        return "the server did not answer in time"
    if isinstance(exc, requests.exceptions.TooManyRedirects):
        return "too many redirects"
    if isinstance(exc, requests.exceptions.ChunkedEncodingError):
        return "the connection was closed before the file was complete"
    if isinstance(exc, requests.exceptions.ConnectionError):
        return "no connection to the server"
    return type(exc).__name__


def _open(url: str, method: str, session=None, headers: Optional[dict] = None):
    """Ask for `url`, following redirects one by one: each is checked before anything is sent to it,
    so a redirect can't lead the download off https. Returns the open response (`.url`: where it ended)."""
    import requests
    start = here = check_url(url)
    for _ in range(MAX_REDIRECTS + 1):
        try:
            response = (session or requests).request(
                method, here, stream=True, timeout=TIMEOUT, allow_redirects=False,
                headers={"User-Agent": USER_AGENT, "Accept": "*/*", "Accept-Encoding": "identity", **(headers or {})})
        except requests.exceptions.RequestException as exc:
            raise PackagingError(f"could not reach {host_of(here)}: {_reason(exc)}") from None
        location = response.headers.get("Location")
        if response.status_code not in (301, 302, 303, 307, 308) or not location:
            return response
        response.close()
        try:
            here = check_url(urljoin(here, location))
        except PackagingError as exc:
            raise PackagingError(f"{host_of(start)} redirects to a link that is not accepted: {exc}") from None
    raise PackagingError(f"{host_of(start)}: too many redirects")


def _header_name(disposition: str) -> Optional[str]:
    """The file name of a Content-Disposition header (RFC 6266: filename*= beats filename=)."""
    star = re.search(r"filename\*\s*=\s*([^']*)'[^']*'([^;]+)", disposition, re.I)
    if star:
        try:
            return unquote(star.group(2).strip(), encoding=star.group(1) or "utf-8")
        except LookupError:
            return unquote(star.group(2).strip())
    plain = re.search(r'filename\s*=\s*("([^"]*)"|[^;]+)', disposition, re.I)
    if plain:
        return (plain.group(2) if plain.group(2) is not None else plain.group(1)).strip()
    return None


def _clean(name: Optional[str]) -> str:
    """A name a server sent, as a plain file name: no folders, no control characters, no dot-file."""
    name = re.split(r"[/\\]", (name or "").strip())[-1]
    name = re.sub(r"[\x00-\x1f:]", "_", name).lstrip(".").strip()
    return name[:120]


def file_name(response, url: str) -> str:
    """What to call the file: as the server names it, else the last part of the link it led to."""
    candidates = [_header_name(response.headers.get("Content-Disposition", "")),
                  unquote(urlsplit(response.url).path.rsplit("/", 1)[-1]),
                  unquote(urlsplit(url).path.rsplit("/", 1)[-1])]
    names = [n for n in (_clean(c) for c in candidates) if n]
    for name in names:
        if name.lower().endswith(SUFFIXES):
            return name
    return names[0] if names else "download"


def _sniff(path: Path) -> Optional[str]:
    """.pkg, .dmg, "zip", "html" or None, by the file's own bytes."""
    with path.open("rb") as fh:
        head = fh.read(512)
        size = fh.seek(0, os.SEEK_END)
        tail = b""
        if size >= 512:
            fh.seek(size - 512)
            tail = fh.read(512)
    if head.startswith(b"xar!"):
        return ".pkg"
    if tail.startswith(b"koly"):                    # the trailer of a disk image
        return ".dmg"
    if head.startswith(b"PK\x03\x04"):
        return "zip"
    if re.match(rb"\s*(<!doctype|<html|<\?xml)", head, re.I):
        return "html"
    return None


def _installer_name(name: str, path: Path, content_type: str, host: str) -> str:
    """The name the installer is kept under; raises if the file is no .dmg, .pkg or .zip.
    Whether a .zip holds an installer is found out when it is inspected (sources.open_source)."""
    kind = _sniff(path)
    if kind == "html" or (kind is None and content_type.startswith("text/html")):
        raise PackagingError(f"the link leads to a web page at {host}, not to an installer: "
                             "use the direct link to the .dmg, .pkg or .zip")
    if name.lower().endswith(SUFFIXES):
        if name.lower().endswith((".pkg", ".mpkg")) and kind != ".pkg":
            raise PackagingError(f"{name} from {host} is not an installer package (it does not start like one)")
        if name.lower().endswith(".zip") and kind != "zip":
            raise PackagingError(f"{name} from {host} is not a zip archive (it does not start like one)")
        return name
    if kind in (".pkg", ".dmg", "zip"):             # a link like /download?platform=mac
        stem = name.rsplit(".", 1)[0] if "." in name else name
        return f"{stem or 'download'}{kind if kind.startswith('.') else '.zip'}"
    raise PackagingError(f"the link serves {name!r}, which is neither a .dmg, a .pkg nor a .zip")


def fetch(url: str, folder: Path, progress: ProgressLike = None, session=None) -> Download:
    """Download the installer at `url` into `folder`. Nothing is left behind if it fails."""
    reporter = as_reporter(progress)
    url = check_url(url)
    host = host_of(url)
    folder.mkdir(parents=True, exist_ok=True)
    response = _open(url, "GET", session)
    tmp = None
    try:
        if response.status_code != 200:
            raise PackagingError(f"{host} answered {response.status_code} {response.reason or ''}".rstrip()
                                 + " for the download link")
        name = file_name(response, url)
        # Content-Length counts the bytes on the wire: it says nothing if the server compressed them anyway.
        length = response.headers.get("Content-Length") or ""
        total = int(length) if length.isdigit() and not response.headers.get("Content-Encoding") else 0
        reporter.log(f"downloading {name} from {host_of(response.url)}"
                     + (f" ({total / 1e6:.1f} MB)" if total else ""))
        digest = hashlib.sha256()
        fd, tmp = tempfile.mkstemp(prefix=".download-", dir=str(folder))
        size = 0
        import requests
        try:
            with os.fdopen(fd, "wb") as fh, reporter.task("downloading", total or 1) as task:
                for chunk in response.iter_content(CHUNK):
                    fh.write(chunk)
                    digest.update(chunk)
                    size += len(chunk)
                    if total:
                        task.advance(len(chunk))
        except requests.exceptions.RequestException as exc:
            raise PackagingError(f"the download from {host} broke off after {size / 1e6:.1f} MB: "
                                 f"{_reason(exc)}") from None
        except OSError as exc:
            raise PackagingError(f"the download could not be written to {folder}: {exc.strerror or exc}") from None
        if total and size != total:
            raise PackagingError(f"the download from {host} is incomplete: {size} of {total} bytes")
        if size == 0:
            raise PackagingError(f"{host} sent an empty file")
        name = _installer_name(name, Path(tmp), response.headers.get("Content-Type", "").lower(), host)
        target = folder / name
        os.chmod(tmp, 0o644)
        os.replace(tmp, target)
        tmp = None
        got = Download(path=target, url=url, final_url=_bare(response.url), name=name, size=size,
                       sha256=digest.hexdigest(), etag=response.headers.get("ETag"),
                       last_modified=response.headers.get("Last-Modified"),
                       at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
        reporter.log(f"downloaded {name}: {size / 1e6:.1f} MB, sha256 {got.sha256[:16]}…")
        return got
    finally:
        response.close()
        if tmp:
            Path(tmp).unlink(missing_ok=True)


def probe(url: str, session=None) -> dict:
    """What the link serves right now, without downloading it: final_url, etag, last_modified, size
    (each None if the server doesn't say). Raises PackagingError if the link can't be asked."""
    response = _open(url, "HEAD", session)
    try:
        if response.status_code in (403, 405, 501):         # no HEAD here: ask with GET, read nothing
            response.close()
            response = _open(url, "GET", session)
        if response.status_code != 200:
            raise PackagingError(f"{host_of(url)} answered {response.status_code} for the download link")
        length = response.headers.get("Content-Length")
        return {"final_url": _bare(response.url), "etag": response.headers.get("ETag"),
                "last_modified": response.headers.get("Last-Modified"),
                "size": int(length) if length and length.isdigit() else None,
                "name": file_name(response, url)}
    finally:
        response.close()


def unchanged(now: dict, record: Optional[dict]) -> Optional[bool]:
    """Is what the link serves now (`probe`) the file of the last download (`record`)?

    True / False where the server's answer tells; None where it doesn't (no record, or a server
    that sends neither an ETag nor a date): then only a download can say.
    """
    if not record:
        return None
    if now.get("size") is not None and record.get("size") is not None and now["size"] != record["size"]:
        return False
    if now.get("etag") and record.get("etag"):
        return now["etag"] == record["etag"]
    if now.get("last_modified") and record.get("last_modified"):
        return now["last_modified"] == record["last_modified"]
    if now.get("final_url") and record.get("final_url") and now["final_url"] != record["final_url"]:
        return False                                # a "latest" link that now leads to another file
    return None
