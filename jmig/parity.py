"""Dev/prod parity and the multi-site status overview.

`parity` compares the latest audit of a prod site with the latest audit of its dev
twin taken at the same stage. Anything prod has that dev didn't (an extension, a
different version, another template) was never tested by the dev rehearsal.
"""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

from .config import REPORTS_DIR, available_sites

STALE_HOURS = 24


def latest_audit(site_name: str, label: str | None = None) -> Path | None:
    pattern = f"audit-*-{label}.json" if label else "audit-*.json"
    files = sorted((REPORTS_DIR / site_name / "audits").glob(pattern), key=lambda p: p.stat().st_mtime)
    return files[-1] if files else None


def _age_hours(path: Path) -> float:
    return (dt.datetime.now().timestamp() - path.stat().st_mtime) / 3600


def _ext_key(e: dict) -> str:
    folder = f"{e['folder']}/" if e.get("folder") else ""
    return f"{e['type']}:{folder}{e['element']} (client {e['client_id']})"


def _mm(v: str | None) -> str:
    """major.minor of a version string."""
    if not v:
        return "?"
    import re
    nums = re.findall(r"\d+", v)
    return ".".join(nums[:2]) if nums else "?"


def _default_template(facts: dict) -> str | None:
    for s in facts.get("template_styles") or []:
        if int(s["client_id"]) == 0 and str(s["home"]) == "1":
            return s["template"]
    return None


def compare(dev_file: Path, prod_file: Path) -> tuple[list[tuple[str, str]], dict]:
    dev = json.loads(dev_file.read_text())["facts"]
    prod = json.loads(prod_file.read_text())["facts"]
    out: list[tuple[str, str]] = []

    def add(level, msg):
        out.append((level, msg))

    if dev.get("joomla_version") != prod.get("joomla_version"):
        add("BLOCKER", f"Joomla version differs: dev {dev.get('joomla_version')} vs prod {prod.get('joomla_version')}. "
                       "Audit both at the same stage before comparing.")
    for label, key in (("Database", "db_version"),):
        if _mm(dev.get(key)) != _mm(prod.get(key)):
            add("WARN", f"{label} differs: dev {dev.get(key)} vs prod {prod.get(key)}")
    dphp, pphp = (dev.get("php") or {}).get("php"), (prod.get("php") or {}).get("php")
    if not (dphp and pphp):
        add("INFO", "PHP not compared (run both audits with --probe-php)")
    elif _mm(dphp) != _mm(pphp):
        add("WARN", f"PHP differs: dev {dphp} vs prod {pphp}")
    if _default_template(dev) != _default_template(prod):
        add("BLOCKER", f"Default site template differs: dev {_default_template(dev)} vs prod {_default_template(prod)}")

    dext = {_ext_key(e): e for e in dev.get("third_party_extensions") or []}
    pext = {_ext_key(e): e for e in prod.get("third_party_extensions") or []}
    for k in sorted(set(pext) - set(dext)):
        add("BLOCKER", f"Extension on prod but not dev (untested): {k} v{pext[k].get('version')}")
    for k in sorted(set(dext) - set(pext)):
        add("INFO", f"Extension on dev only: {k}")
    for k in sorted(set(dext) & set(pext)):
        d, p = dext[k], pext[k]
        if (d.get("version") or "") != (p.get("version") or ""):
            add("WARN", f"Version differs for {k}: dev {d.get('version')} vs prod {p.get('version')}")
        if int(d.get("enabled", 0)) != int(p.get("enabled", 0)):
            add("WARN", f"Enabled state differs for {k}: dev {d.get('enabled')} vs prod {p.get('enabled')}")

    for key in ("dbtype", "cache_handler", "session_handler", "sef", "sef_rewrite", "force_ssl"):
        dv, pv = (dev.get("config") or {}).get(key), (prod.get("config") or {}).get(key)
        if dv != pv:
            add("INFO", f"configuration.php ${key}: dev {dv!r} vs prod {pv!r}")

    new_mods = sorted(set(prod.get("module_types") or {}) - set(dev.get("module_types") or {}))
    if new_mods:
        add("WARN", f"Module types published on prod but not dev: {', '.join(new_mods)}")
    new_tags = sorted(set(prod.get("content_tags") or {}) - set(dev.get("content_tags") or {}))
    if new_tags:
        add("WARN", f"Content plugin tags on prod but not dev: {', '.join('{' + t + '}' for t in new_tags)}")
    if not out:
        add("OK", "No differences in the compared facts")
    return out, {"dev": dev.get("joomla_version"), "prod": prod.get("joomla_version")}


def status_rows() -> list[dict]:
    rows = []
    for name in available_sites():
        f = latest_audit(name)
        row = {"site": name, "joomla": "-", "blockers": "-", "warnings": "-", "audited": "never", "snapshots": 0}
        if f:
            data = json.loads(f.read_text())
            levels = [x["level"] for x in data.get("findings", [])]
            row.update(joomla=data["facts"].get("joomla_version", "?"), blockers=levels.count("BLOCKER"),
                       warnings=levels.count("WARN"),
                       audited=dt.datetime.fromtimestamp(f.stat().st_mtime).strftime("%Y-%m-%d %H:%M"),
                       php=(data["facts"].get("php") or {}).get("php", "-"))
        runs = sorted((REPORTS_DIR / name / "runs").glob("*/state.json"), key=lambda p: p.stat().st_mtime)
        if runs:
            st = json.loads(runs[-1].read_text())
            row["run"] = f"{st.get('stage')}: {st.get('status')}" + (
                f" @ {st.get('current_step')}" if st.get("status") != "complete" else "")
        else:
            row["run"] = "-"
        snaps = sorted((REPORTS_DIR / name / "snapshots").glob("*.json"), key=lambda p: p.stat().st_mtime)
        row["snapshots"] = len(snaps)
        row["last_snapshot"] = snaps[-1].stem if snaps else "-"
        rows.append(row)
    return rows
