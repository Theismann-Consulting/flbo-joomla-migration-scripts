"""Site settings and credentials from .env files.

Lookup order for every JMIG_* key (first hit wins):
  1. sites/<site>.env           per-site settings and credentials
  2. the process environment    includes the project-root .env, which
                                `pipenv run` loads automatically (shared defaults)
Anything still missing that's a secret (passwords, API token) is prompted for.
"""
from __future__ import annotations

import datetime as _dt
import os
import stat
import sys
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parent.parent
SITES_DIR = ROOT / "sites"
REPORTS_DIR = ROOT / "reports"

SECRET_ENV_KEYS = ("JMIG_SFTP_PASSWORD", "JMIG_DB_PASSWORD", "JMIG_API_TOKEN")


@dataclass
class Site:
    name: str
    env: dict = field(default_factory=dict)

    def get(self, key: str, default: str = "") -> str:
        val = self.env.get(key)
        if val in (None, ""):
            val = os.environ.get(key, "")
        return val if val not in (None, "") else default

    # convenience accessors
    @property
    def url(self) -> str:
        return self.get("JMIG_SITE_URL").rstrip("/")

    @property
    def sftp_host(self) -> str:
        return self.get("JMIG_SFTP_HOST")

    @property
    def sftp_port(self) -> int:
        return int(self.get("JMIG_SFTP_PORT", "22"))

    @property
    def sftp_user(self) -> str:
        return self.get("JMIG_SFTP_USER")

    @property
    def web_root(self) -> str:
        return self.env.get("_web_root_override") or (self.get("JMIG_WEB_ROOT", "/").rstrip("/") or "/")

    @web_root.setter
    def web_root(self, value: str) -> None:
        self.env["_web_root_override"] = value

    @property
    def server_root(self) -> str:
        return self.get("JMIG_SERVER_ROOT").rstrip("/")

    @property
    def report_dir(self) -> Path:
        d = REPORTS_DIR / self.name
        d.mkdir(parents=True, exist_ok=True)
        return d

    def subdir(self, name: str) -> Path:
        d = self.report_dir / name
        d.mkdir(parents=True, exist_ok=True)
        return d


def timestamp() -> str:
    return _dt.datetime.now().strftime("%Y%m%d-%H%M%S")


def available_sites() -> list[str]:
    return sorted(p.name[:-4] for p in SITES_DIR.glob("*.env"))


def _check_permissions(path: Path, values: dict) -> None:
    if not any(values.get(k) for k in SECRET_ENV_KEYS):
        return
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode & 0o077:
        print(f"[warn] {path} holds credentials but is readable by others "
              f"(mode {oct(mode)}). Fix with: chmod 600 {path}", file=sys.stderr)


def load_site(name: str) -> Site:
    path = SITES_DIR / f"{name}.env"
    if not path.exists():
        example = SITES_DIR / "site.env.example"
        raise SystemExit(
            f"No site file {path}.\nAvailable: {', '.join(available_sites()) or 'none'}\n"
            f"Create one with: cp {example} {path} && chmod 600 {path}")
    values = {k: v for k, v in dotenv_values(path).items() if v is not None}
    _check_permissions(path, values)
    site = Site(name=name, env=values)
    if not site.url:
        raise SystemExit(f"JMIG_SITE_URL is not set in {path}")
    return site


def site_role(site: Site) -> str:
    """'dev' or 'prod': JMIG_ROLE if set, else from the name (<name>-prod → prod)."""
    role = site.get("JMIG_ROLE").lower()
    if role:
        if role not in ("dev", "prod"):
            raise SystemExit(f"JMIG_ROLE={role!r} in sites/{site.name}.env: use 'dev' or 'prod'")
        return role
    return "prod" if site.name.endswith("-prod") else "dev"


def dev_twin(site: Site, override: str | None = None) -> str:
    """Name of the dev site whose rehearsal a prod site is checked against (validated)."""
    name = override or site.get("JMIG_DEV_SITE") or (site.name[:-5] + "-dev" if site.name.endswith("-prod") else "")
    if not name:
        raise SystemExit(f"{site.name}: can't tell which dev site rehearses it. Set JMIG_DEV_SITE=<name>-dev "
                         f"in sites/{site.name}.env (available: {', '.join(available_sites())}).")
    if name == site.name:
        raise SystemExit(f"JMIG_DEV_SITE in sites/{site.name}.env points at the site itself; it must name its dev twin.")
    if name not in available_sites():
        raise SystemExit(f"JMIG_DEV_SITE={name!r} in sites/{site.name}.env: no sites/{name}.env "
                         f"(available: {', '.join(available_sites())}).")
    if site_role(load_site(name)) != "dev":
        raise SystemExit(f"JMIG_DEV_SITE={name!r} in sites/{site.name}.env is not a dev site "
                         f"(set JMIG_ROLE=dev in sites/{name}.env, or point at the real dev twin).")
    return name
