"""Global (per admin/Mac) settings, stored in ~/.config/macpackager/config.yaml.

signing:
  identity: "Developer ID Installer: Contoso Ltd (TEAMID1234)"
  sign_by_default: true
identifier_prefix: com.contoso.pkg     # new projects get <prefix>.<app> as package identifier
projects_dir: /Users/me/OneDrive - Contoso/Packaging   # where the web UI keeps its project folders
intune:
  tenant_id: contoso.onmicrosoft.com   # tenant id or domain
  client_id: <application-id>          # app registration (see README)
  sign_in: browser                     # browser | device_code

The Intune values can be overridden per shell with MACPKG_TENANT_ID,
MACPKG_CLIENT_ID and MACPKG_SIGN_IN. The client secret for app-only auth is
never stored here: it only comes from MACPKG_CLIENT_SECRET. The projects folder
can be overridden with `macpackager ui --projects-dir` or MACPKG_PROJECTS_DIR.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Tuple

import yaml

from .util import PackagingError, run

CONFIG_PATH = Path(os.environ.get("MACPKG_CONFIG", Path.home() / ".config" / "macpackager" / "config.yaml"))


@dataclass
class SigningSettings:
    identity: Optional[str] = None
    sign_by_default: bool = False


SIGN_IN_METHODS = ("browser", "device_code")
DEFAULT_SIGN_IN = "browser"
TENANT_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?$")  # tenant id (GUID) or domain
CLIENT_ID_RE = re.compile(r"^[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}$")


@dataclass
class IntuneSettings:
    """The `intune:` section as stored in the file (before environment overrides)."""
    tenant_id: Optional[str] = None
    client_id: Optional[str] = None
    sign_in: Optional[str] = None      # None = DEFAULT_SIGN_IN


@dataclass
class Config:
    signing: SigningSettings = field(default_factory=SigningSettings)
    identifier_prefix: Optional[str] = None
    projects_dir: Optional[str] = None  # absolute path; None = ./projects where the UI is started
    intune: IntuneSettings = field(default_factory=IntuneSettings)


@dataclass
class IntuneConnection:
    """Effective Intune connection: environment variables win over the config file."""
    tenant_id: Optional[str]
    client_id: Optional[str]
    client_secret: Optional[str]
    sign_in: str
    env: Dict[str, bool]               # which of tenant_id/client_id/sign_in came from the environment

    @property
    def configured(self) -> bool:
        return bool(self.tenant_id and self.client_id)


def _text(value) -> Optional[str]:
    return str(value).strip() or None if value is not None else None


def validate_intune(settings: IntuneSettings) -> None:
    if settings.tenant_id and not TENANT_RE.match(settings.tenant_id):
        raise PackagingError(f"invalid tenant {settings.tenant_id!r}: use the tenant id or a domain "
                             "like contoso.onmicrosoft.com")
    if settings.client_id and not CLIENT_ID_RE.match(settings.client_id):
        raise PackagingError(f"invalid client id {settings.client_id!r}: use the Application (client) ID "
                             "of the app registration")
    if settings.sign_in and settings.sign_in not in SIGN_IN_METHODS:
        raise PackagingError(f"invalid sign-in method {settings.sign_in!r}: use {' or '.join(SIGN_IN_METHODS)}")


def resolve_intune(cfg: Config, env: Optional[Mapping[str, str]] = None) -> IntuneConnection:
    """Environment (MACPKG_TENANT_ID, MACPKG_CLIENT_ID, MACPKG_SIGN_IN) > config file > defaults."""
    env = os.environ if env is None else env
    from_env = {"tenant_id": _text(env.get("MACPKG_TENANT_ID")), "client_id": _text(env.get("MACPKG_CLIENT_ID")),
                "sign_in": _text(env.get("MACPKG_SIGN_IN"))}
    sign_in = from_env["sign_in"] or cfg.intune.sign_in or DEFAULT_SIGN_IN
    if sign_in not in SIGN_IN_METHODS:
        where = "MACPKG_SIGN_IN" if from_env["sign_in"] else "intune.sign_in in the config file"
        raise PackagingError(f"{where} must be {' or '.join(SIGN_IN_METHODS)}, not {sign_in!r}")
    return IntuneConnection(tenant_id=from_env["tenant_id"] or cfg.intune.tenant_id,
                            client_id=from_env["client_id"] or cfg.intune.client_id,
                            client_secret=_text(env.get("MACPKG_CLIENT_SECRET")), sign_in=sign_in,
                            env={k: bool(v) for k, v in from_env.items()})


def load_config(path: Path = CONFIG_PATH) -> Config:
    if not path.is_file():
        return Config()
    data = yaml.safe_load(path.read_text()) or {}
    s = data.get("signing") or {}
    i = data.get("intune") or {}
    return Config(signing=SigningSettings(identity=s.get("identity") or None,
                                          sign_by_default=bool(s.get("sign_by_default", False))),
                  identifier_prefix=data.get("identifier_prefix") or None,
                  projects_dir=_text(data.get("projects_dir")),
                  intune=IntuneSettings(tenant_id=_text(i.get("tenant_id")), client_id=_text(i.get("client_id")),
                                        sign_in=_text(i.get("sign_in"))))


def save_config(cfg: Config, path: Path = CONFIG_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {"signing": {"identity": cfg.signing.identity, "sign_by_default": cfg.signing.sign_by_default}}
    if cfg.identifier_prefix:
        data["identifier_prefix"] = cfg.identifier_prefix
    if cfg.projects_dir:
        data["projects_dir"] = cfg.projects_dir
    intune = {k: v for k, v in (("tenant_id", cfg.intune.tenant_id), ("client_id", cfg.intune.client_id),
                                ("sign_in", cfg.intune.sign_in)) if v}
    if intune:
        data["intune"] = intune
    # width: a long value with spaces (a projects folder in "OneDrive - Contoso") stays on one line
    path.write_text(yaml.safe_dump(data, sort_keys=False, width=4096))


def installer_identities() -> List[str]:
    """Valid 'Developer ID Installer' identities in the keychain search list."""
    out = run(["/usr/bin/security", "find-identity", "-v", "-p", "basic"]).stdout.decode()
    return re.findall(r'"(Developer ID Installer: [^"]+)"', out)


def resolve_signing_identity(cfg: Config, recipe_enabled: Optional[bool], recipe_identity: Optional[str],
                             cli_override: Optional[bool] = None) -> Optional[str]:
    """Decide whether to sign and with which identity.

    Precedence: CLI --sign/--no-sign > recipe signing.enabled > global sign_by_default.
    A recipe identity overrides the global one (and implies enabled if 'enabled' is unset).
    Returns the identity to sign with, or None for unsigned.
    """
    if cli_override is not None:
        enabled = cli_override
    elif recipe_enabled is not None:
        enabled = recipe_enabled
    elif recipe_identity:
        enabled = True
    else:
        enabled = cfg.signing.sign_by_default
    if not enabled:
        return None
    identity = recipe_identity or cfg.signing.identity
    if not identity:
        raise PackagingError(
            "signing is enabled but no identity is configured; run "
            "'macpackager config signing --identity \"Developer ID Installer: ...\"'")
    return identity


# Where the projects folder in use came from. "flag" and "env" are fixed for the life of
# the process; "config" and "default" follow the setting (the web UI switches at once).
PROJECTS_SOURCES = ("flag", "env", "config", "default")


def default_projects_dir() -> Path:
    return (Path.cwd() / "projects").resolve()


def normalize_projects_dir(value: Optional[str]) -> Optional[str]:
    """Check a projects folder before it is stored. Empty = None (back to the default).

    The folder must exist: a mistyped path, or a cloud-synced folder whose sync client
    isn't running, should fail here instead of becoming a new, empty folder later.
    Symlinks are kept as typed (e.g. ~/OneDrive - Contoso -> ~/Library/CloudStorage/...).
    """
    text = _text(value)
    if text is None:
        return None
    path = Path(text).expanduser()
    if not path.is_absolute():
        raise PackagingError(f"projects folder must be an absolute path (or start with ~), not {text!r}")
    if not path.is_dir():
        raise PackagingError(f"projects folder not found: {path}" if not path.exists()
                             else f"projects folder is not a folder: {path}")
    return str(path)


def resolve_projects_dir(cfg: Config, override: Optional[Path] = None,
                         env: Optional[Mapping[str, str]] = None) -> Tuple[Path, str]:
    """(folder, source): --projects-dir > MACPKG_PROJECTS_DIR > projects_dir in the config file > ./projects."""
    env = os.environ if env is None else env
    from_env = _text(env.get("MACPKG_PROJECTS_DIR"))
    if override:
        value, source = override, "flag"
    elif from_env:
        value, source = from_env, "env"
    elif cfg.projects_dir:
        value, source = cfg.projects_dir, "config"
    else:
        return default_projects_dir(), "default"
    return Path(value).expanduser().resolve(), source
