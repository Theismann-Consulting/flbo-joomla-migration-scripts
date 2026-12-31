"""The Media Manager S3 adapter: our fork plg_filesystem_js3 (joomla/plg_filesystem_js3/).

build → zip from the repo; install → syntax-checked on the site's PHP, installed with Joomla's
installer; configure → one S3 connection written through Joomla's Extension table, with an
undo record that `jmig <site> restore` (or `js3 <site> restore`) replays.
"""
from __future__ import annotations

import json
import re
import zipfile
from pathlib import Path

from jmig.config import ROOT, REPORTS_DIR, Site, timestamp
from jmig.remote import Remote

from . import bucket as B
from . import joomla as J
from . import settings as S

SRC = ROOT / "joomla" / "plg_filesystem_js3"
SHIPPED = ("js3.xml", "script.plg_filesystem_js3.php", "services", "src", "vendor", "language")


def version() -> str:
    m = re.search(r"<version>([^<]+)</version>", (SRC / "js3.xml").read_text())
    return m.group(1).strip() if m else "0"


def _files() -> list[Path]:
    out = []
    for name in SHIPPED:
        p = SRC / name
        out += [p] if p.is_file() else sorted(f for f in p.rglob("*") if f.is_file() and f.name != ".DS_Store")
    return out


def build(log=print) -> Path:
    dest = REPORTS_DIR / "js3" / f"plg_filesystem_js3-{version()}.zip"
    dest.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as z:
        for f in _files():
            z.write(f, f.relative_to(SRC).as_posix())
    log(f"built {dest} ({len(_files())} files)")
    return dest


def lint(remote: Remote, log=print) -> None:
    php, bad = J.lint(remote, {f.relative_to(SRC).as_posix(): f.read_bytes() for f in _files() if f.suffix == ".php"})
    if bad:
        raise SystemExit(f"The plugin doesn't parse on the site's PHP {php}:\n"
                         + "\n".join(f"  {p}: {e}" for p, e in bad.items()))
    log(f"plugin PHP parses on the site's PHP {php}")


def installed(remote: Remote) -> dict | None:
    return J.get_extension(remote, "plugin", "js3", "filesystem")


def install(remote: Remote, apply: bool, log=print) -> None:
    row = installed(remote)
    have = json.loads(row["manifest_cache"] or "{}").get("version") if row else None
    if have == version():
        log(f"plg_filesystem_js3 {have} is already installed")
        return
    log(f"{'APPLY ' if apply else 'DRYRUN'} install plg_filesystem_js3 {version()} (now: {have or 'not installed'})")
    if not apply:
        return
    lint(remote, log)
    J.install_package(remote, build(log), log=log)


def connection(site: Site, acl: str) -> dict:
    m = S.media(site)
    c = S.creds(site, "MEDIA")
    known = m["region"] in {"us-east-1", "us-east-2", "us-west-1", "us-west-2", "af-south-1", "ap-east-1",
                            "ap-south-1", "ap-south-2", "ap-northeast-1", "ap-northeast-2", "ap-northeast-3",
                            "ap-southeast-1", "ap-southeast-2", "ap-southeast-3", "ap-southeast-4", "ca-central-1",
                            "cn-north-1", "cn-northwest-1", "eu-central-1", "eu-central-2", "eu-west-1",
                            "eu-west-2", "eu-west-3", "eu-south-1", "eu-south-2", "eu-north-1", "sa-east-1",
                            "me-central-1", "me-south-1", "il-central-1"}
    return {
        "label": m["label"],
        # "cloudfront" = files are served from a public base URL (CloudFront or a public bucket folder);
        # plain "s3" would hand out signed URLs that expire after an hour, useless inside articles.
        "type": "cloudfront",
        "customendpoint": "",
        "accesskey": c.access_key,
        "secretkey": c.secret_key,
        "cdn_url": S.media_url(site),
        "dualstack": "1",
        "bucket": m["bucket"],
        "signature": "v4",
        "region": m["region"] if known else "custom",
        "custom_region": "" if known else m["region"],
        "pathaccess": "virtualhost",
        "directory": m["directory"],
        "storage_class": "STANDARD",
        "acl": acl,
        "caching": "0",
        "cache_time": "300",
    }


def _mask(params: str) -> str:
    return re.sub(r'("secretkey"\s*:\s*")[^"]*(")', r"\1********\2", params or "")


def configure(remote: Remote, site: Site, apply: bool, log=print) -> Path | None:
    row = installed(remote)
    tag = "APPLY " if apply else "DRYRUN"
    if not row:
        if apply:
            raise SystemExit("plg_filesystem_js3 isn't installed yet: run `js3 <site> media-plugin --apply` first")
        log(f"{tag} (after installing) enable plg_filesystem_js3 with one S3 connection")
        return None
    current = json.loads(row["params"] or "{}")
    conn = connection(site, B.media_acl(site))
    params = dict(current)
    conns = dict(current.get("connections") or {})
    slot = next((k for k, v in conns.items() if (v or {}).get("label") == conn["label"]), f"connections{len(conns)}")
    conns[slot] = conn
    params["connections"] = conns
    params.setdefault("preview", "always")
    new = json.dumps(params, separators=(",", ":"))
    if json.loads(new) == current and int(row["enabled"]) == 1:
        log(f"plg_filesystem_js3 already has the '{conn['label']}' connection → s3://{conn['bucket']}/{conn['directory']}")
        return None
    log(f"{tag} plg_filesystem_js3 [{row['extension_id']}]: connection '{conn['label']}' → s3://{conn['bucket']}/"
        f"{conn['directory']} served from {conn['cdn_url']} (ACL {conn['acl']}); enabled {row['enabled']} → 1")
    if not apply:
        return None
    B.require_safe(site, "MEDIA", log)  # the editor links files by their CloudFront URL from here on
    old = J.set_extension(remote, int(row["extension_id"]), params=new, enabled=1)
    ops = [{"op": "update", "table": f"{remote.prefix}extensions", "key": "extension_id", "id": row["extension_id"],
            "col": "params", "old": old["params"]},
           {"op": "update", "table": f"{remote.prefix}extensions", "key": "extension_id", "id": row["extension_id"],
            "col": "enabled", "old": old["enabled"]}]
    p = site.subdir("changes") / f"{timestamp()}-js3-media-plugin.json"
    p.write_text(json.dumps({"site": site.name, "fix": "js3-media-plugin", "ops": ops}, indent=2, default=str))
    p.chmod(0o600)
    log(f"Media Manager now shows the '{conn['label']}' S3 folder (adapter {S.adapter_id(site)}). Undo record: {p}")
    return p
