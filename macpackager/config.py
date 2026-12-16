"""Global (per admin/Mac) settings, stored in ~/.config/macpackager/config.yaml.

signing:
  identity: "Developer ID Installer: Contoso Ltd (TEAMID1234)"
  sign_by_default: true
identifier_prefix: com.contoso.pkg     # new projects get <prefix>.<app> as package identifier
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional

import yaml

from .util import PackagingError, run

CONFIG_PATH = Path(os.environ.get("MACPKG_CONFIG", Path.home() / ".config" / "macpackager" / "config.yaml"))


@dataclass
class SigningSettings:
    identity: Optional[str] = None
    sign_by_default: bool = False


@dataclass
class Config:
    signing: SigningSettings = field(default_factory=SigningSettings)
    identifier_prefix: Optional[str] = None


def load_config(path: Path = CONFIG_PATH) -> Config:
    if not path.is_file():
        return Config()
    data = yaml.safe_load(path.read_text()) or {}
    s = data.get("signing") or {}
    return Config(signing=SigningSettings(identity=s.get("identity") or None,
                                          sign_by_default=bool(s.get("sign_by_default", False))),
                  identifier_prefix=data.get("identifier_prefix") or None)


def save_config(cfg: Config, path: Path = CONFIG_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {"signing": {"identity": cfg.signing.identity, "sign_by_default": cfg.signing.sign_by_default}}
    if cfg.identifier_prefix:
        data["identifier_prefix"] = cfg.identifier_prefix
    path.write_text(yaml.safe_dump(data, sort_keys=False))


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


def projects_dir(override: Optional[Path] = None) -> Path:
    """Where project folders live: explicit override > MACPKG_PROJECTS_DIR > ./projects."""
    value = override or os.environ.get("MACPKG_PROJECTS_DIR") or (Path.cwd() / "projects")
    return Path(value).expanduser().resolve()
