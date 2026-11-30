"""Shared steps for moving a site to a Cassiopeia child template (used by site-migrations/<site>/migrate.py).

A site script defines SETTINGS (template name, Cassiopeia options, module position map …) and calls main().
Everything site-specific stays in the site's folder; this module is the same for every site.
Not part of jmig: it uses jmig as a library (SFTP, DB bridge, undo records, syntax check, page checks).

Steps:  build | deploy [--apply] | switch [--apply] | check
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))  # repo root, for `import jmig`

from jmig.config import load_site, timestamp  # noqa: E402
from jmig.fixes import Fixer, contact_tabs_from_core  # noqa: E402
from jmig.knowledge import GENERATED_MARK  # noqa: E402
from jmig.remote import Remote  # noqa: E402

REQUIRED = ("template", "from_template", "style_params", "positions")


class Migration:
    """One site's move to its Cassiopeia child. `settings` is the site script's SETTINGS dict."""

    def __init__(self, settings: dict, template_src: Path, contact_tabs_render: str | None = None):
        missing = [k for k in REQUIRED if k not in settings]
        if missing:
            raise SystemExit(f"SETTINGS is missing: {', '.join(missing)}")
        self.S = settings
        self.src = template_src
        self.contact_render = contact_tabs_render  # PHP that renders contact sections as tabs, or None to skip

    # ── files ──────────────────────────────────────────────────────────────────────
    def files_for(self, remote: Remote) -> dict[str, bytes]:
        """{site path: content} for the child template, plus generated layouts."""
        name = self.S["template"]
        out: dict[str, bytes] = {}
        for p in sorted(self.src.rglob("*")):
            if p.is_dir() or p.name.startswith("."):
                continue
            rel = p.relative_to(self.src).as_posix()
            dest = f"media/templates/site/{name}/{rel[6:]}" if rel.startswith("media/") else f"templates/{name}/{rel}"
            out[dest] = p.read_bytes()
        if self.contact_render:
            core = remote.read_text("components/com_contact/tmpl/contact/default.php")
            gen = contact_tabs_from_core(core, GENERATED_MARK, self.contact_render) if core else None
            if gen:
                out[f"templates/{name}/html/com_contact/contact/default.php"] = gen.encode()
            else:
                print("note: core contact layout not recognised; contact tabs layout not generated")
        return out

    def build(self, remote: Remote, site) -> Path:
        name = self.S["template"]
        zpath = site.subdir("packages") / f"tpl_{name}-{timestamp()}.zip"
        with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
            for path, data in self.files_for(remote).items():
                prefix = f"templates/{name}/"
                z.writestr(path[len(prefix):] if path.startswith(prefix)
                           else "media/" + path[len(f"media/templates/site/{name}/"):], data)
        return zpath

    # ── install / sync ─────────────────────────────────────────────────────────────
    def installed(self, remote: Remote) -> bool:
        return bool(remote.scalar("SELECT COUNT(*) FROM #__extensions WHERE type = 'template' AND client_id = 0 "
                                  "AND element = %s", (self.S["template"],)))

    def wait_installed(self, remote: Remote, site, zpath: Path, timeout: int = 4 * 3600) -> None:
        print("ACTION NEEDED: install the child template once with Joomla's installer:")
        print(f"    {site.url}/administrator/index.php?option=com_installer&view=install")
        print(f"    'Upload Package File' → {zpath}")
        print("    (watching for the install; Ctrl-C is safe)", flush=True)
        start = time.time()
        while True:
            try:
                if self.installed(remote):
                    print(f"detected: '{self.S['template']}' is installed", flush=True)
                    return
            except Exception as exc:  # dropped connection during a long wait: reconnect and keep waiting
                print(f"    (connection hiccup: {type(exc).__name__}; reconnecting)", flush=True)
                remote.close()
            if time.time() - start > timeout:
                raise SystemExit("timed out waiting for the install")
            time.sleep(15)

    def sync(self, remote: Remote, site, apply: bool) -> int:
        """Write the child's files where they differ (syntax-checked, undoable, pages re-checked with rollback)."""
        fx = Fixer(remote, site, apply=apply, log=print)
        planned = []
        for path, data in self.files_for(remote).items():
            cur = remote.read_bytes(path)
            if cur == data:
                continue
            if apply and path.endswith(".php"):
                ok, err = fx._php_syntax(data.decode())
                if not ok:
                    raise SystemExit(f"{path} wouldn't parse on the site's PHP: {err}")
            planned.append((path, None if cur is None else cur.decode("utf-8", "replace"), data.decode("utf-8", "replace")))
            print(f"{'APPLY ' if apply else 'DRYRUN'} {path}: {'create' if cur is None else 'update'}")
        if apply and planned:
            fx.verify_paths.update(self.S.get("verify_paths", []))
            res = fx._write_planned(planned)
            if res.get("rolled_back"):
                raise SystemExit("a page broke after writing the files; everything was rolled back")
            fx._save_undo(f"{self.S['template']}-template-files")
            Fixer(remote, site, apply=True, log=lambda m: None).clear_cache()
        if not planned:
            print("child template files are up to date")
        return len(planned)

    # ── switch ─────────────────────────────────────────────────────────────────────
    def switch(self, remote: Remote, site, apply: bool) -> None:
        """Make the child the site template. Every DB change is recorded for `jmig restore`."""
        S = self.S
        if not self.installed(remote):
            raise SystemExit(f"'{S['template']}' isn't installed yet: run the deploy step first")
        fx = Fixer(remote, site, apply=apply, log=print)
        style = remote.query("SELECT id, params FROM #__template_styles WHERE client_id = 0 AND template = %s "
                             "ORDER BY id LIMIT 1", (S["template"],))[0]
        sid = int(style["id"])
        params = json.loads(style["params"] or "{}") or {}
        params.update(S["style_params"])
        fx._update("#__template_styles", "id", sid, "params", json.dumps(params))
        if S.get("style_title"):
            fx._update("#__template_styles", "id", sid, "title", S["style_title"])
        for s in remote.query("SELECT id, home FROM #__template_styles WHERE client_id = 0"):
            want = "1" if int(s["id"]) == sid else "0"
            if str(s["home"]) != want:
                fx._update("#__template_styles", "id", s["id"], "home", want)
        by_module = S.get("position_by_module", {})
        main_menu = S.get("main_menu")
        for m in remote.query("SELECT id, module, position, params FROM #__modules WHERE client_id = 0 AND published >= 0"):
            new = by_module.get(m["module"]) or S["positions"].get(m["position"] or "")
            target = new or m["position"]
            if new and new != m["position"]:
                fx._update("#__modules", "id", m["id"], "position", new)
            if main_menu and m["module"] == "mod_menu" and target == main_menu["position"]:
                p = json.loads(m["params"] or "{}") or {}
                if p.get("layout") != main_menu["layout"]:
                    p["layout"] = main_menu["layout"]
                    fx._update("#__modules", "id", m["id"], "params", json.dumps(p))
        fm = S.get("footer_module")
        if fm and not remote.scalar("SELECT COUNT(*) FROM #__modules WHERE client_id = 0 AND published = 1 AND position = %s",
                                    (fm["position"],)):
            print(f"{'APPLY ' if apply else 'DRYRUN'} create module '{fm['title']}' ({fm['module']}) in {fm['position']}")
            if apply:
                remote.execute("INSERT INTO #__modules (title, note, content, ordering, position, checked_out, "
                               "checked_out_time, publish_up, publish_down, published, module, access, showtitle, params, "
                               "client_id, language) VALUES (%s, '', '', 1, %s, NULL, NULL, NULL, NULL, 1, %s, 1, %s, '{}', 0, '*')",
                               (fm["title"], fm["position"], fm["module"], fm.get("showtitle", 0)))
                mid = int(remote.scalar("SELECT MAX(id) FROM #__modules WHERE module = %s AND position = %s",
                                        (fm["module"], fm["position"])))
                remote.execute("INSERT INTO #__modules_menu (moduleid, menuid) VALUES (%s, 0)", (mid,))
                fx.undo.append({"op": "delete_row", "table": "#__modules_menu", "key": "moduleid", "id": mid})
                fx.undo.append({"op": "delete_row", "table": "#__modules", "key": "id", "id": mid})
        fx._save_undo(f"{S['template']}-template-switch")
        if apply:
            Fixer(remote, site, apply=True, log=lambda m: None).clear_cache()

    # ── check ──────────────────────────────────────────────────────────────────────
    @staticmethod
    def check(site) -> int:
        from jmig import snapshot as SNAP
        from jmig import visual as V
        ref = site.get("JMIG_REFERENCE_URL")
        if not ref:
            raise SystemExit(f"set JMIG_REFERENCE_URL in sites/{site.name}.env (the site to look like)")
        snap = SNAP.crawl(site)
        res = V.run(site, V.site_paths(snap, site.url), f"template-check-{timestamp()}", reference=ref)
        for r in sorted(res["rows"], key=lambda r: {"PROBLEM": 0, "REVIEW": 1, "OK": 2}[r["verdict"]]):
            if r["verdict"] != "OK":
                print(f"{r['verdict']:7} {r['path']}  {'; '.join(r['reasons'][:3])}")
        c = res["counts"]
        print(f"PROBLEM {c['PROBLEM']}  REVIEW {c['REVIEW']}  OK {c['OK']} → {res['report']}")
        return 1 if c["PROBLEM"] else 0

    # ── CLI ─────────────────────────────────────────────────────────────────────────
    def main(self, doc: str = __doc__) -> int:
        ap = argparse.ArgumentParser(description=doc, formatter_class=argparse.RawDescriptionHelpFormatter)
        ap.add_argument("site", help="jmig site name, e.g. mysite-dev")
        ap.add_argument("step", choices=["build", "deploy", "switch", "check"])
        ap.add_argument("--apply", action="store_true")
        a = ap.parse_args()
        site = load_site(a.site)
        if a.step == "check":
            return self.check(site)
        with Remote(site) as r:
            if a.step == "build":
                print(f"built {self.build(r, site)}")
            elif a.step == "deploy":
                if not self.installed(r):
                    self.wait_installed(r, site, self.build(r, site))
                self.sync(r, site, a.apply)
            else:
                self.switch(r, site, a.apply)
        if not a.apply and a.step in ("deploy", "switch"):
            print("\n(dry run: nothing changed; add --apply)")
        return 0
