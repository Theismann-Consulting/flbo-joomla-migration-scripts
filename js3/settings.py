"""js3 settings (JS3_* keys), read the same way as jmig's: sites/<site>.env first, then the
process environment (which includes the project-root .env under `pipenv run`).

Blank secrets are prompted for and never stored.
"""
from __future__ import annotations

import getpass
from dataclasses import dataclass

from jmig.config import Site, site_role

SECRET_KEYS = ("JS3_AWS_SECRET_ACCESS_KEY", "JS3_BACKUP_SECRET_ACCESS_KEY", "JS3_MEDIA_SECRET_ACCESS_KEY",
               "JS3_AKEEBA_DLID")

_prompted: dict[tuple[str, str], str] = {}


def _flag(v: str, default: bool) -> bool:
    if v == "":
        return default
    return v.lower() in ("1", "true", "yes", "on")


def secret(site: Site, key: str, label: str) -> str:
    val = site.get(key)
    if val:
        return val
    if (site.name, key) not in _prompted:
        _prompted[(site.name, key)] = getpass.getpass(f"{label} for {site.name} (not stored): ").strip()
    return _prompted[(site.name, key)]


@dataclass
class Creds:
    access_key: str
    secret_key: str


def creds(site: Site, scope: str) -> Creds:
    """AWS keys for `scope` ('BACKUP' or 'MEDIA'): JS3_<SCOPE>_* if set, else the shared JS3_AWS_*."""
    ak = site.get(f"JS3_{scope}_ACCESS_KEY_ID") or site.get("JS3_AWS_ACCESS_KEY_ID")
    if not ak:
        raise SystemExit(f"Set JS3_{scope}_ACCESS_KEY_ID (or JS3_AWS_ACCESS_KEY_ID) in sites/{site.name}.env")
    if site.get(f"JS3_{scope}_ACCESS_KEY_ID"):
        sk = secret(site, f"JS3_{scope}_SECRET_ACCESS_KEY", f"AWS secret key ({scope.lower()})")
    else:
        sk = secret(site, "JS3_AWS_SECRET_ACCESS_KEY", "AWS secret key")
    return Creds(ak, sk)


def region(site: Site, scope: str) -> str:
    return site.get(f"JS3_{scope}_REGION") or site.get("JS3_REGION", "us-east-1")


def require(site: Site, key: str) -> str:
    val = site.get(key)
    if not val:
        raise SystemExit(f"Set {key} in sites/{site.name}.env (template: sites/site.env.example)")
    return val


# ── backups (Akeeba) ────────────────────────────────────────────────────────
def backup(site: Site) -> dict:
    return {
        "bucket": require(site, "JS3_BACKUP_BUCKET"),
        # <role>/backups: the folder the bucket's lifecycle rules expire, never served by CloudFront
        "directory": "/" + site.get("JS3_BACKUP_DIRECTORY", f"{site_role(site)}/backups").strip("/"),
        "region": region(site, "BACKUP"),
        "profile": int(site.get("JS3_AKEEBA_PROFILE", "1")),
        "delete_local": _flag(site.get("JS3_BACKUP_DELETE_LOCAL"), True),
        "each_part": _flag(site.get("JS3_BACKUP_PROCESS_EACH_PART"), True),
        "abort_on_fail": _flag(site.get("JS3_BACKUP_FAIL_ON_UPLOAD_ERROR"), False),
    }


# ── media (Media Manager + existing images) ─────────────────────────────────
def cdn_site(site: Site) -> str:
    """The site's path segment on the shared media distributions: JS3_CDN_SITE, else the site name without
    -dev/-prod and without separators (mysite-dev → mysite, my-club-prod → myclub)."""
    explicit = site.get("JS3_CDN_SITE")
    if explicit:
        return explicit
    base = site.name[:-4] if site.name.endswith("-dev") else site.name[:-5] if site.name.endswith("-prod") else site.name
    return "".join(ch for ch in base.lower() if ch.isalnum())


def media(site: Site) -> dict:
    # the bucket folder holding this site's upload folders (images/, files/…): <role>/media/<site>, the path the
    # shared dev/prod distribution routes to this site's bucket. Backups (<role>/backups) are outside it.
    directory = site.get("JS3_MEDIA_DIRECTORY", f"{site_role(site)}/media/{cdn_site(site)}").strip("/")
    return {
        "bucket": require(site, "JS3_MEDIA_BUCKET"),
        "directory": directory,
        "region": region(site, "MEDIA"),
        "url": site.get("JS3_MEDIA_URL").rstrip("/"),
        "acl": site.get("JS3_MEDIA_ACL", "none").lower(),
        "max_mb": float(site.get("JS3_MEDIA_MAX_MB", "0") or 0),
        "label": site.get("JS3_MEDIA_LABEL", "s3"),
        "sources": site.get("JS3_MEDIA_SOURCES", "auto"),
        "cache_control": site.get("JS3_MEDIA_CACHE_CONTROL", "public, max-age=604800"),
        "exclude_tables": [t.strip() for t in site.get("JS3_REWRITE_EXCLUDE_TABLES").split(",") if t.strip()],
    }


def media_url(site: Site) -> str:
    url = media(site)["url"]
    if not url:
        raise SystemExit(f"Set JS3_MEDIA_URL in sites/{site.name}.env: the CloudFront URL of the bucket folder "
                         f"JS3_MEDIA_DIRECTORY, e.g. https://dxxxxxxxxxxxx.cloudfront.net/"
                         f"{site_role(site)}/media/{cdn_site(site)} (the shared {site_role(site)} distribution)")
    return url


def adapter_id(site: Site) -> str:
    """The Media Manager adapter id of the S3 connection, as used in joomlaImage:// references."""
    return f"js3-{media(site)['label']}"
