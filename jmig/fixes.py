"""Targeted fixes for common upgrade problems.

Every fix is a DRY RUN unless apply=True. Each applied fix writes an undo
record to reports/<site>/changes/, which `jmig <site> restore <file>` replays.
"""
from __future__ import annotations

import json
import re
import stat
from pathlib import Path

import requests

from . import knowledge as K
from .config import Site, timestamp
from .remote import Remote


def _same_value(old, new) -> bool:
    if old == new or str(old) == str(new):
        return True
    try:
        return json.loads(old) == json.loads(new)
    except (TypeError, ValueError):
        return False


class Fixer:
    def __init__(self, remote: Remote, site: Site, apply: bool, log=print):
        self.r, self.site, self.apply, self.log = remote, site, apply, log
        self.undo: list[dict] = []
        self.verify_paths: set[str] = set()  # keywords of pages to re-check after writing (e.g. "contact")

    def _say(self, msg: str):
        self.log(("APPLY  " if self.apply else "DRYRUN ") + msg)

    def _save_undo(self, name: str) -> Path | None:
        self.r.end_writes()  # every fix ends here: the bridge goes back to read-only
        return self._save_undo_file(name)

    def _save_undo_file(self, name: str) -> Path | None:
        if not (self.apply and self.undo):
            return None
        p = self.site.subdir("changes") / f"{timestamp()}-{name}.json"
        p.write_text(json.dumps({"site": self.site.name, "fix": name, "ops": self.undo}, indent=2, default=str))
        self.log(f"Undo record: {p}")
        return p

    # ── DB helpers recording undo info ─────────────────────────────────────
    def _update(self, table: str, key: str, ident, col: str, new):
        old = self.r.scalar(f"SELECT `{col}` FROM {table} WHERE `{key}` = %s", (ident,))
        if _same_value(old, new):
            return  # nothing to change (JSON compared by content, not formatting)
        self._say(f"{table}.{col} [{key}={ident}]: {old!r} → {new!r}")
        if self.apply:
            self.r.execute(f"UPDATE {table} SET `{col}` = %s WHERE `{key}` = %s", (new, ident))
            self.undo.append({"op": "update", "table": table, "key": key, "id": ident, "col": col, "old": old})

    def _delete(self, table: str, where: str, args: tuple, label: str):
        rows = self.r.query(f"SELECT * FROM {table} WHERE {where}", args)
        for row in rows:
            self._say(f"delete from {table}: {label}")
        if self.apply and rows:
            self.r.execute(f"DELETE FROM {table} WHERE {where}", args)
            self.undo += [{"op": "insert", "table": table, "row": r} for r in rows]

    # ── fixes ─────────────────────────────────────────────────────────────
    def paths(self):
        """Point tmp_path / log_path in configuration.php at the real directories."""
        raw = self.r.read_text("configuration.php")
        cfg = self.r.joomla_config()
        # Already fine? (both configured paths exist on the server)
        ok = {k: self.r.isdir(self.r.server_to_sftp(cfg.get(k, ""))) if cfg.get(k) else False
              for k in ("tmp_path", "log_path")}
        if all(ok.values()) and self.r.server_root:
            self._say(f"configuration.php tmp_path/log_path already point at existing directories "
                      f"(server root {self.r.server_root!r}, {self.r.server_root_source})")
            return
        # Need the real absolute path: ask PHP rather than trusting configuration
        root_prefix = self.r.detect_server_root()
        root = root_prefix + self.r.path("")
        self._say(f"server root {root_prefix!r} ({self.r.server_root_source}); Joomla root {root}")
        want = {"tmp_path": f"{root}/tmp", "log_path": f"{root}/administrator/logs"}
        new = raw
        for k, v in want.items():
            if not self.r.isdir(self.r.server_to_sftp(v)):
                raise SystemExit(f"Refusing: {v} ({self.r.server_to_sftp(v)} over SFTP) doesn't exist.")
            new = re.sub(rf"(public\s+\${k}\s*=\s*)'[^']*'", lambda m: f"{m.group(1)}'{v}'", new)
        if new == raw:
            self._say("configuration.php already correct")
            return
        for k, v in want.items():
            self._say(f"configuration.php ${k} = '{v}'")
        if self.apply:
            # local backup only: a .bak next to the site would be web-readable and leak the DB password
            bak = self.site.subdir("backups") / f"configuration-{timestamp()}.php"
            bak.write_text(raw)
            bak.chmod(0o600)
            self._write_protected("configuration.php", new.encode())
            self.log(f"Previous configuration.php saved locally: {bak}")

    def _write_protected(self, rel: str, data: bytes):
        st = self.r.stat(rel)
        mode = stat.S_IMODE(st.st_mode) if st else 0o644
        try:
            if not mode & stat.S_IWUSR:
                self.r.sftp.chmod(self.r.path(rel), mode | stat.S_IWUSR)
            self.r.write_bytes(rel, data)
        finally:
            if st:
                self.r.sftp.chmod(self.r.path(rel), mode)

    def clear_cache(self):
        """Empty cache/, administrator/cache/ and tmp/ (keeps index.html)."""
        total = 0
        for d in ("cache", "administrator/cache", "tmp"):
            entries = sorted(self.r.walk(d), key=lambda x: -x[0].count("/"))  # deepest first
            files = [(p, a) for p, a in entries if not stat.S_ISDIR(a.st_mode or 0) and p != f"{d}/index.html"]
            size = sum(a.st_size or 0 for _, a in files)
            self._say(f"{d}: remove {len(files)} files ({size/1e6:.1f} MB)")
            total += len(files)
            if self.apply:
                for p, _ in files:
                    self.r.remove(p)
                for p, a in entries:
                    if stat.S_ISDIR(a.st_mode or 0):
                        try:
                            self.r.sftp.rmdir(self.r.path(p))
                        except IOError:
                            pass
        self.log(f"{total} files {'removed' if self.apply else 'would be removed'} (no undo for cache clearing)")

    def removed_api(self, hits: list[dict] | None = None) -> dict:
        """Third-party plugins calling functions Joomla 4 removed: repair the calls that have an exact replacement
        (isSite()/isAdmin() → isClient(), fine on Joomla 3.7+ too), disable the plugins that can't be repaired.
        Files are syntax-checked, written all-or-nothing, pages re-checked with rollback, all undoable."""
        import re as _re
        from .audit import scan_removed_api
        hits = scan_removed_api(self.r, 4) if hits is None else hits
        res = {"repaired": [], "disabled": []}
        planned = []
        for h in [h for h in hits if h.get("repairable")]:
            for path in h["files"]:
                src = self.r.read_text(path)
                if src is None:
                    continue
                out = []
                for line in src.split("\n"):
                    if not any(g in line for g in K.REMOVED_API_GUARDS):
                        for rx, new in K.REMOVED_API_REPAIRS.values():
                            line = _re.sub(rx, new, line)
                    out.append(line)
                new = "\n".join(out)
                if new == src:
                    continue
                ok, err = self._php_syntax(new) if self.apply else (True, "")
                if not ok:
                    raise RuntimeError(f"{path}: repaired code wouldn't parse ({err}); nothing written")
                planned.append((path, src, new))
                self.log(f"{'APPLY ' if self.apply else 'DRYRUN'} {path}: {h['why']} → isClient()")
            res["repaired"].append(h["extension_id"])
        if self.apply and planned:
            w = self._write_planned(planned)
            if w.get("rolled_back"):
                raise RuntimeError("a page broke after repairing plugin code; the changes were rolled back")
        bad = [h["extension_id"] for h in hits if not h.get("repairable")]
        if bad:
            self.disable_ext(bad)
            res["disabled"] = bad
        if self.apply:
            self._save_undo("removed-api")
        if not hits:
            self.log("no enabled plugins call functions Joomla 4 removed")
        return res

    def disable_ext(self, ids: list[int], force: bool = False, api=None):
        """Disable extensions. With `api` (J4+), plugins go through the Web Services API;
        anything the API can't toggle (components/modules on any version, all of J3)
        falls back to a recorded DB update."""
        for i in ids:
            row = self.r.query("SELECT extension_id, name, type, element, enabled FROM #__extensions WHERE extension_id = %s", (i,))
            if not row:
                self._say(f"extension {i} not found")
                continue
            if i < 10000 and not force:
                self._say(f"{i} {row[0]['element']} looks like a core extension; use --force to disable it anyway")
                continue
            if api is not None and row[0]["type"] == "plugin":
                self._say(f"API: disable plugin [{i}] {row[0]['element']} (was enabled={row[0]['enabled']})")
                if self.apply:
                    api.set_plugin_enabled(i, False)
                    self.undo.append({"op": "api_plugin", "id": i, "old": int(row[0]["enabled"])})
                continue
            self._update("#__extensions", "extension_id", i, "enabled", 0)
        self._save_undo("disable-ext")

    def remove_orphans(self, only_ids: list[int] | None = None):
        from .audit import Audit
        a = Audit(self.r, self.site)
        a.major = 0
        a.check_extensions()
        orphans = [e for e in a.orphans if not only_ids or int(e["extension_id"]) in only_ids]
        if not orphans:
            self._say("no orphaned extensions")
        for e in orphans:
            eid = int(e["extension_id"])
            label = f"[{eid}] {e['type']}:{e['element']}"
            self._delete("#__update_sites_extensions", "extension_id = %s", (eid,), label + " update-site link")
            self._delete("#__schemas", "extension_id = %s", (eid,), label + " schema")
            self._delete("#__extensions", "extension_id = %s", (eid,), label)
        self._save_undo("remove-orphans")

    def disable_update_sites(self, ids: list[int] | None = None, unreachable: bool = False):
        rows = self.r.query("SELECT update_site_id, name, location FROM #__update_sites WHERE enabled = 1")
        for r in rows:
            sid = int(r["update_site_id"])
            if ids and sid not in ids:
                continue
            if unreachable:
                try:
                    ok = requests.get(r["location"], timeout=10, stream=True).status_code < 400
                except requests.RequestException:
                    ok = False
                if ok:
                    continue
            elif not ids:
                continue
            self._update("#__update_sites", "update_site_id", sid, "enabled", 0)
        self._save_undo("disable-update-sites")

    def utf8mb4(self, tables: list[str] | None = None):
        """Convert third-party tables to utf8mb4 (core tables are left to Joomla's Database Fix)."""
        from .knowledge import CORE_TABLES
        prefix = self.r.prefix
        rows = self.r.query("SELECT TABLE_NAME, TABLE_COLLATION FROM information_schema.TABLES "
                            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_TYPE = 'BASE TABLE'")
        todo = [r for r in rows if r["TABLE_NAME"].startswith(prefix)
                and r["TABLE_COLLATION"] and not r["TABLE_COLLATION"].startswith("utf8mb4")
                and r["TABLE_NAME"][len(prefix):] not in CORE_TABLES
                and (not tables or r["TABLE_NAME"] in tables)]
        if not todo:
            self._say("no third-party tables need converting")
        for r in todo:
            name, coll = r["TABLE_NAME"], r["TABLE_COLLATION"]
            charset = coll.split("_", 1)[0]
            self._say(f"ALTER TABLE {name} CONVERT TO utf8mb4 / utf8mb4_unicode_ci (was {coll})")
            if self.apply:
                self.r.execute(f"ALTER TABLE `{name}` CONVERT TO CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
                self.undo.append({"op": "sql", "label": f"{name} back to {coll}",
                                  "sql": f"ALTER TABLE `{name}` CONVERT TO CHARACTER SET {charset} COLLATE {coll}"})
        self._save_undo("utf8mb4")


    def disable_passwordless(self, api=None):
        """Turn off Joomla 4+'s passwordless login (System - WebAuthn Passwordless Login plugin),
        which adds the "Web Authentication" button to every login form."""
        rows = self.r.query("SELECT extension_id, enabled FROM #__extensions "
                            "WHERE type = 'plugin' AND folder = 'system' AND element = 'webauthn'")
        if not rows:
            self._say("no WebAuthn passwordless-login plugin (Joomla 3, or already uninstalled)")
            return
        eid, enabled = int(rows[0]["extension_id"]), int(rows[0]["enabled"])
        if self.r.table_exists("#__webauthn_credentials"):
            n = self.r.scalar("SELECT COUNT(DISTINCT user_id) FROM #__webauthn_credentials") or 0
            if n:
                self._say(f"note: {n} user(s) registered a passwordless key; they can still log in with their password")
        if not enabled:
            self._say(f"passwordless login is already off (plugin {eid})")
            return
        if api is not None:
            self._say(f"API: disable plugin [{eid}] system/webauthn (passwordless login)")
            if self.apply:
                api.set_plugin_enabled(eid, False)
                self.undo.append({"op": "api_plugin", "id": eid, "old": 1})
        else:
            self._update("#__extensions", "extension_id", eid, "enabled", 0)
        self._save_undo("disable-passwordless")

    def schema_resume(self):
        """Continue Joomla's core database update where a failed Joomla Update stopped (see jmig/schema.py)."""
        from . import schema as SC
        if self.apply:
            from .backup import dump
            path = dump(self.r, self.site, "pre-schema-resume", progress=lambda m: None)
            self.log(f"database dumped first: {path}")
        res = SC.resume(self.r, apply=self.apply, log=lambda m: self._say(m))
        if self.apply and res["files"]:
            self.log("Next: re-run Joomla's post-update steps once: System → Update → Joomla → "
                     "'Reinstall Joomla core files' (or Upload & Update the same version).")
        return res

    def _write_planned(self, planned: list) -> dict:
        """Write planned (path, original|None, new) files all-or-nothing, re-check pages, roll back if any broke."""
        bdir = self.site.subdir("backups") / "template-compat" / timestamp()
        check_urls = self._verify_urls()
        before_all = self._statuses(check_urls)
        before = before_all.get(self.site.url + "/", 0)
        written = []
        n0 = len(self.undo)  # a rollback only drops the undo entries of this pass
        try:
            for rel, src, new in planned:
                if src is None:  # a file jmig creates (with any folders it needs)
                    import posixpath as _pp
                    made = [] if self.r.isdir(_pp.dirname(rel)) else self.r.makedirs(_pp.dirname(rel))
                    self.r.write_bytes(rel, new.encode())
                    written.append((rel, None))
                    self.undo.append({"op": "delete", "path": rel, "dirs": made})
                    continue
                local = bdir / rel
                local.parent.mkdir(parents=True, exist_ok=True)
                local.write_text(src)
                local.chmod(0o600)
                self.r.write_bytes(rel, new.encode())
                written.append((rel, src))
                self.undo.append({"op": "file", "path": rel, "backup": str(local)})
        except Exception as exc:
            # all-or-nothing: put back everything this pass already wrote
            for rel, src in reversed(written):
                try:
                    self.r.remove(rel) if src is None else self.r.write_bytes(rel, src.encode())
                except Exception:
                    pass
            for u in reversed([u for u in self.undo if u.get("op") == "delete"]):
                for d in reversed(u.get("dirs", [])):
                    try:
                        self.r.sftp.rmdir(self.r.path(d))
                    except OSError:
                        pass
            self.undo = self.undo[:n0] + [u for u in self.undo[n0:] if u.get("op") not in ("file", "delete")]
            raise RuntimeError(f"template-compat: writing failed ({type(exc).__name__}: {exc}); "
                               f"all {len(written)} file(s) written in this pass were rolled back") from exc
        after_all = self._statuses(check_urls)
        after = after_all.get(self.site.url + "/", 0)
        broke = [u for u in check_urls if 0 < before_all.get(u, 0) < 500 and (after_all.get(u, 0) >= 500 or not after_all.get(u))]
        if broke:
            self.log(f"pages that broke: {', '.join(broke)}")
        if broke or (before and before < 500 and (after >= 500 or after == 0)):
            for rel, src in written:
                if src is None:
                    self.r.remove(rel)
                else:
                    self.r.write_bytes(rel, src.encode())
            self.undo = self.undo[:n0] + [u for u in self.undo[n0:] if u.get("op") not in ("file", "delete")]
            self.log(f"ROLLED BACK: the home page went from HTTP {before} to {after} after these changes; "
                     f"all {len(written)} file(s) restored. Run `jmig {self.site.name} diagnose` to see why.")
            return {"rolled_back": len(written)}
        self.log(f"checked {len(check_urls)} page(s) after changes: all fine (home HTTP {after})")
        return {"rolled_back": 0}

    def _apply_template_rules(self, rel: str, base: str, text: str) -> tuple[str, list[str], list[str]]:
        """Apply TEMPLATE_FIXES to one file's text. Returns (new text, fix messages, review messages).
        Never touches a line that already carries a `jmig:` marker, so a second pass is a no-op."""
        from .knowledge import TEMPLATE_FIXES
        fixes, reviews = [], []
        new = text
        for label, rx, repl, path_rx in TEMPLATE_FIXES:
            if path_rx and not re.search(path_rx, "/" + rel):
                continue
            if repl is None:
                for m in re.finditer(rx, new):
                    ln = new.count("\n", 0, m.start()) + 1
                    reviews.append(f"{rel}:{ln}  {label}: {new.splitlines()[ln - 1].strip()[:120]}")
                continue
            count = 0
            cur = new

            def sub(m, cur=cur):
                nonlocal count
                ls = cur.rfind("\n", 0, m.start()) + 1
                le = cur.find("\n", m.end())
                if "jmig:" in cur[ls: le if le != -1 else None]:
                    return m.group(0)  # already handled by an earlier pass
                count += 1
                return m.expand(repl)
            new = re.sub(rx, sub, cur)
            if count:
                fixes.append(f"{rel}: {count}x {label}")
        if rel == f"{base}/index.php":
            new, added = self._ensure_jquery(base, new)
            if added:
                fixes.append(f"{rel}: load jQuery (template JS uses it; J4 no longer loads it implicitly)")
        return new, fixes, reviews

    def _php_syntax(self, code: str) -> tuple[bool, str]:
        """Parse `code` with the site's own PHP (one-time probe) without executing it."""
        import base64
        b64 = base64.b64encode(code.encode()).decode()
        res = self.r.php_probe(
            "try { token_get_all(base64_decode('%s'), TOKEN_PARSE); echo json_encode(['ok' => true]); }"
            " catch (\\ParseError $e) { echo json_encode(['ok' => false, 'error' => $e->getMessage(),"
            " 'line' => $e->getLine()]); }" % b64)
        return bool(res.get("ok")), f"{res.get('error')} (line {res.get('line')})" if not res.get("ok") else ""

    def _home_status(self) -> int:
        try:
            return requests.get(self.site.url + "/", timeout=60).status_code
        except requests.RequestException:
            return 0

    def _verify_urls(self) -> list[str]:
        """Home page plus up to 8 pages from the latest snapshot (pages matching verify_paths first)."""
        urls = [self.site.url + "/"]
        snaps = sorted(self.site.subdir("snapshots").glob("*.json"), key=lambda p: p.stat().st_mtime)
        if snaps:
            pages = [u for u, p in json.loads(snaps[-1].read_text())["pages"].items() if p.get("status") == 200]
            keyed = [u for u in pages if any(k in u for k in self.verify_paths)]
            urls += (keyed + [u for u in pages if u not in keyed])[:8]
        return list(dict.fromkeys(urls))

    def _statuses(self, urls: list[str]) -> dict:
        out = {}
        for u in urls:
            try:
                out[u] = requests.get(u, timeout=60).status_code
            except requests.RequestException:
                out[u] = 0
        return out

    def template_copy(self) -> dict:
        """For a site already upgraded with in-place repairs: move them into the copy (see template_compat)."""
        return self.template_compat(force_copy=True)

    def template_compat(self, templates: list[str] | None = None, force_copy: bool = False) -> dict:
        """Repair known J3→J4 code breaks in the site's own templates and layout overrides.

        By default the repairs go into a copy, `<site>_<env>_updated`, which takes over the original's
        styles and menu assignments; the original template stays installed and untouched
        (JMIG_TEMPLATE_COPY=0 repairs in place instead). Every changed file is (1) re-run through the rules
        to prove the change is stable, (2) parsed by the site's own PHP before upload, and (3) backed up
        locally with an undo record. After writing, the home page is fetched; if it was working before and
        now errors, this pass is rolled back automatically."""
        if templates is None:
            rows = self.r.query("SELECT DISTINCT template FROM #__template_styles WHERE client_id = 0")
            templates = [row["template"] for row in rows if row["template"] not in ("cassiopeia", "system")]
        if force_copy or self.site.get("JMIG_TEMPLATE_COPY", "1").lower() not in ("0", "no", "false", "off"):
            try:
                templates = self._use_copies(templates)
            except Exception:
                self._save_undo("template-compat")  # whatever was copied/registered so far can be undone
                raise
        res = self._compat_pass(templates)
        self._save_undo("template-compat")
        return res

    # ── template copies ──────────────────────────────────────────────────────
    COPY_MARK = "jmig: copy of"

    def copy_name(self, tpl: str) -> str:
        """`<site>_<env>_updated` (e.g. mysite_dev_updated). If the site has a second template to copy,
        that one gets its own name added so the two don't collide."""
        from .config import site_role
        base = re.sub(r"-(dev|prod)$", "", self.site.name)
        name = re.sub(r"[^a-z0-9_]", "_", f"{base}_{site_role(self.site)}_updated".lower())
        xml = self.r.read_text(f"templates/{name}/templateDetails.xml")
        if xml is not None and f"{self.COPY_MARK} {tpl}," not in xml:
            name = re.sub(r"[^a-z0-9_]", "_", f"{name}_{tpl}".lower())  # taken by a copy of another template
        return name

    def _is_copy(self, tpl: str) -> bool:
        return self.COPY_MARK in (self.r.read_text(f"templates/{tpl}/templateDetails.xml") or "")

    def _copy_source(self, tpl: str) -> str | None:
        """The template a jmig copy was made from (from its templateDetails.xml mark)."""
        m = re.search(rf"{re.escape(self.COPY_MARK)} ([\w.-]+),",
                      self.r.read_text(f"templates/{tpl}/templateDetails.xml") or "")
        return m.group(1) if m else None

    def _templates_in_use(self) -> set[str]:
        rows = self.r.query("SELECT DISTINCT s.template FROM #__template_styles s WHERE s.client_id = 0 AND "
                            "(s.home <> '0' OR s.id IN (SELECT template_style_id FROM #__menu "
                            "WHERE client_id = 0 AND published >= 0))")
        return {r_["template"] for r_ in rows}

    def _use_copies(self, templates: list[str]) -> list[str]:
        """Swap each in-use original that needs repairs for its copy (made and activated here if missing)."""
        in_use = self._templates_in_use()
        out = []
        for tpl in templates:
            if self._is_copy(tpl):
                src = self._copy_source(tpl)
                if src:
                    self._repoint_module_layouts(src, tpl)
                out.append(tpl)  # our own copy: repaired in place
                continue
            if tpl not in in_use:
                continue  # unused original: leave it alone
            dst = self.copy_name(tpl)
            registered = self.r.scalar("SELECT COUNT(*) FROM #__extensions WHERE type = 'template' AND client_id = 0 "
                                       "AND element = %s", (dst,))
            history = {} if registered else self._inplace_history(tpl)
            if not registered:
                if not history:
                    probe = Fixer(self.r, self.site, apply=False, log=lambda m: None)._compat_pass([tpl])
                    if not probe["fixed"]:
                        out.append(tpl)  # nothing to repair: no copy needed
                        continue
                self._say(f"copy template {tpl} → {dst} and make it the active template"
                          + (f"; then put back the {len(history)} file(s) of {tpl} that jmig repaired in place earlier, "
                             "so the original is as it was before jmig" if history else
                             " (the original stays installed and unchanged)"))
                if not self.apply:
                    out.append(tpl)  # dry run: show the repairs against the original
                    continue
                urls = self._verify_urls()
                before = self._statuses(urls)
                n0 = len(self.undo)
                self._copy_template(tpl, dst)  # copies the template as it is now (already repaired, if it was)
                self._activate_copy(tpl, dst)
                if history:
                    self._restore_original(tpl, history)
                after = self._statuses(urls)
                broke = [u for u in urls if 0 < before.get(u, 0) < 500 and not 0 < after.get(u, 0) < 500]
                if broke:
                    self._rollback_since(n0, "template-copy")
                    raise RuntimeError(f"pages broke after switching to {dst} ({', '.join(broke)}); "
                                       "the copy was removed and the site put back as it was")
                self._say(f"{dst} is active; {len(urls)} page(s) re-checked: fine")
            else:
                self._activate_copy(tpl, dst)
            out.append(dst)
        return out

    def _inplace_history(self, tpl: str) -> dict:
        """Files under templates/<tpl> that earlier template-compat runs changed in place: path → the first undo op
        recorded for it ('file' = jmig's backup of the original, 'delete' = a file jmig created)."""
        first: dict[str, dict] = {}
        for f in sorted(self.site.subdir("changes").glob("*-template-compat.json")):
            try:
                ops = json.loads(f.read_text()).get("ops", [])
            except ValueError:
                continue
            for op in ops:
                path = op.get("path", "")
                if op.get("op") in ("file", "delete") and path.startswith(f"templates/{tpl}/") and path not in first:
                    first[path] = op
        return first

    def _restore_original(self, tpl: str, history: dict) -> None:
        """Put templates/<tpl> back as it was before jmig's in-place repairs (each step backed up and undoable)."""
        bdir = self.site.subdir("backups") / "template-copy" / timestamp()
        restored = removed = missing = 0
        for path, op in sorted(history.items()):
            cur = self.r.read_bytes(path)
            if op["op"] == "file":
                orig = Path(op["backup"])
                if not orig.exists():
                    missing += 1
                    self._say(f"SKIP {path}: jmig's backup of the original is gone ({orig}); left as it is")
                    continue
                data = orig.read_bytes()
                if cur == data:
                    continue
            elif cur is None:
                continue  # a file jmig created that's already gone
            if cur is not None:
                local = bdir / path
                local.parent.mkdir(parents=True, exist_ok=True)
                local.write_bytes(cur)
                local.chmod(0o600)
                self.undo.append({"op": "file", "path": path, "backup": str(local)})
            if op["op"] == "file":
                self.r.write_bytes(path, data)
                restored += 1
            else:
                self.r.remove(path)
                removed += 1
                for d in reversed(op.get("dirs", [])):
                    try:
                        self.r.sftp.rmdir(self.r.path(d))
                    except OSError:
                        pass
        self._say(f"original {tpl}: {restored} file(s) restored, {removed} jmig-added file(s) removed"
                  + (f", {missing} left as they are (backup missing)" if missing else ""))

    def _rollback_since(self, n0: int, label: str) -> None:
        """Undo this run's ops from index n0 on, straight away."""
        ops = self.undo[n0:]
        if not ops:
            return
        tmp = self.site.subdir("changes") / f"{timestamp()}-{label}-rollback.json"
        tmp.write_text(json.dumps({"site": self.site.name, "fix": label, "ops": ops}, indent=2, default=str))
        restore(self.r, tmp, apply=True, log=self.log)
        del self.undo[n0:]

    def _copy_template(self, src: str, dst: str) -> None:
        """Copy templates/<src> to templates/<dst> and register it (extension row, language files, styles)."""
        import stat as _stat
        base, new_base = f"templates/{src}", f"templates/{dst}"
        if self.r.isdir(new_base):
            raise RuntimeError(f"{new_base} already exists but isn't registered in Joomla; remove it or "
                               "register it first (nothing was copied)")
        self.undo.append({"op": "delete_tree", "path": new_base})
        text_ext = (".php", ".css", ".js", ".xml", ".ini", ".json", ".less", ".scss", ".html", ".txt")
        n = 0
        for rel, a in sorted(self.r.walk(base)):
            if _stat.S_ISDIR(a.st_mode or 0):
                continue
            data = self.r.read_bytes(rel)
            if data is None:
                continue
            if rel.lower().endswith(text_ext):  # keep the copy self-contained
                data = data.replace(f"templates/{src}/".encode(), f"templates/{dst}/".encode())
            out_rel = new_base + rel[len(base):].replace(f"tpl_{src}.", f"tpl_{dst}.")
            if out_rel == f"{new_base}/templateDetails.xml":
                x = data.decode("utf-8", "replace")
                x = re.sub(r"<name>[^<]*</name>", f"<name>{dst}</name>", x, count=1)
                mark = f"<!-- {self.COPY_MARK} {src}, made {timestamp()} by jmig template-compat -->"
                m = re.search(r"\?>", x)
                x = x[:m.end()] + "\n" + mark + x[m.end():] if m and x.lstrip().startswith("<?xml") else mark + "\n" + x
                data = x.encode()
            self.r.write_bytes(out_rel, data)
            n += 1
        self._say(f"copied {n} files {base} → {new_base}")
        for lang in self.r.listdir("language"):
            for suffix in (".ini", ".sys.ini"):
                rel = f"language/{lang.filename}/{lang.filename}.tpl_{src}{suffix}"
                data = self.r.read_bytes(rel)
                if data is not None:
                    new_rel = f"language/{lang.filename}/{lang.filename}.tpl_{dst}{suffix}"
                    self.r.write_bytes(new_rel, data)
                    self.undo.append({"op": "delete", "path": new_rel, "dirs": []})
        ext = self.r.query("SELECT * FROM #__extensions WHERE type = 'template' AND client_id = 0 AND element = %s",
                           (src,))[0]
        row = {k: v for k, v in ext.items() if k != "extension_id"}
        row.update(element=dst, name=dst)
        try:
            mc = json.loads(row.get("manifest_cache") or "{}") or {}
            mc["name"] = dst
            row["manifest_cache"] = json.dumps(mc)
        except ValueError:
            pass
        new_id = self._insert("#__extensions", "extension_id", row)
        self._say(f"registered template {dst} (extension {new_id})")
        for st in self.r.query("SELECT * FROM #__template_styles WHERE client_id = 0 AND template = %s ORDER BY id",
                               (src,)):
            r_ = {k: v for k, v in st.items() if k != "id"}
            r_.update(template=dst, home="0", title=f"{st['title']} (updated)")
            sid = self._insert("#__template_styles", "id", r_)
            self._say(f"style {st['id']} '{st['title']}' copied as style {sid}")

    def _insert(self, table: str, key: str, row: dict) -> int:
        cols = list(row)
        self.r.execute(f"INSERT INTO {table} ({', '.join(f'`{c}`' for c in cols)}) VALUES ({', '.join(['%s'] * len(cols))})",
                       tuple(row[c] for c in cols))
        new_id = int(self.r.scalar(f"SELECT MAX(`{key}`) FROM {table}"))
        self.undo.append({"op": "delete_row", "table": table, "key": key, "id": new_id})
        return new_id

    def _activate_copy(self, src: str, dst: str) -> None:
        """Move the default style and menu assignments from the original's styles to the copy's matching styles."""
        orig = self.r.query("SELECT id, title, home FROM #__template_styles WHERE client_id = 0 AND template = %s", (src,))
        copies = {s["title"]: s for s in self.r.query("SELECT id, title FROM #__template_styles WHERE client_id = 0 "
                                                       "AND template = %s", (dst,))}
        mapping = {}
        for o in orig:
            c = copies.get(f"{o['title']} (updated)")
            if c:
                mapping[int(o["id"])] = int(c["id"])
        for o in orig:
            new = mapping.get(int(o["id"]))
            if new and str(o["home"]) != "0":
                self._update("#__template_styles", "id", new, "home", o["home"])
                self._update("#__template_styles", "id", o["id"], "home", "0")
        if mapping:
            ids = ", ".join(str(i) for i in mapping)
            for m in self.r.query(f"SELECT id, template_style_id FROM #__menu WHERE client_id = 0 AND template_style_id IN ({ids})"):
                self._update("#__menu", "id", m["id"], "template_style_id", mapping[int(m["template_style_id"])])
        self._repoint_module_layouts(src, dst)

    def _repoint_module_layouts(self, src: str, dst: str) -> None:
        """Modules whose layout names the original template ("layout": "<src>:<name>") make Joomla load that
        template's unrepaired override even though the copy is active. Point them at the copy's override."""
        rows = self.r.query("SELECT id, module, params FROM #__modules WHERE client_id = 0 AND params LIKE %s",
                            (f'%"layout":"{src}:%',))
        for m in rows:
            try:
                params = json.loads(m["params"] or "{}")
            except ValueError:
                continue
            layout = params.get("layout") or ""
            if not layout.startswith(f"{src}:"):
                continue
            name = layout.split(":", 1)[1]
            if not self.r.exists(f"templates/{dst}/html/{m['module']}/{name}.php"):
                self._say(f"REVIEW module {m['id']} ({m['module']}) uses layout {layout}, "
                          f"but {dst} has no html/{m['module']}/{name}.php; left as it is")
                continue
            params["layout"] = f"{dst}:{name}"
            self._update("#__modules", "id", m["id"], "params", json.dumps(params, separators=(",", ":")))

    def _compat_pass(self, templates: list[str]) -> dict:
        bdir = self.site.subdir("backups") / "template-compat" / timestamp()
        planned: list[tuple[str, str, str]] = []  # (rel, original, new)
        fixed = review = 0
        for tpl in templates:
            base = f"templates/{tpl}"
            for rel, _ in sorted(self.r.walk(base, maxdepth=8)):
                if not rel.endswith(".php"):
                    continue
                src = self.r.read_text(rel)
                if src is None:
                    continue
                new, fixes, reviews = self._apply_template_rules(rel, base, src)
                for r_ in reviews:
                    self._say(f"REVIEW {r_}")
                review += len(reviews)
                if new == src:
                    continue
                again, more, _ = self._apply_template_rules(rel, base, new)
                if again != new:
                    self._say(f"SKIP {rel}: the fix isn't stable on a second pass ({'; '.join(more)}). Not writing it.")
                    continue
                if self.apply:
                    ok, err = self._php_syntax(new)
                    if not ok:
                        self._say(f"SKIP {rel}: the fixed file wouldn't parse on the site's PHP: {err}. Not writing it.")
                        continue
                for msg in fixes:
                    self._say(msg)
                fixed += len(fixes)
                planned.append((rel, src, new))
        for tpl in templates:
            fixed += self._plan_compat_css(f"templates/{tpl}", planned)
            fixed += self._plan_chromes(tpl, planned)
            fixed += self._plan_login_layout(f"templates/{tpl}", planned)
            fixed += self._plan_contact_tabs(f"templates/{tpl}", planned)
        if self.apply and planned:
            res = self._write_planned(planned)
            if res.get("rolled_back"):
                return {"fixed": 0, "review": review, "rolled_back": res["rolled_back"], "templates": templates}
        if not fixed and not review:
            self._say("no known J3→J4 code breaks found in " + ", ".join(templates))
        return {"fixed": fixed, "review": review, "templates": templates}

    def _plan_compat_css(self, base: str, planned: list) -> int:
        """For a J3 (Bootstrap 2 / IcoMoon) template: add jmig-j4-compat.css and Joomla 4's icon CSS,
        loaded after the template's own stylesheet. Updates `planned` in place; returns fixes counted."""
        from .knowledge import COMPAT_CSS, COMPAT_CSS_NAME, COMPAT_CSS_VERSION
        css_dir = f"{base}/css"
        if not self._is_j3_template(base):
            return 0
        count = 0
        target = f"{css_dir}/{COMPAT_CSS_NAME}"
        want = COMPAT_CSS.replace("{version}", str(COMPAT_CSS_VERSION)) + self._heading_compat_css(base)
        current = self.r.read_text(target)
        if current is None or (current.startswith("/* jmig-j4-compat") and current != want):
            planned.append((target, current, want))
            self._say(f"{target}: {'create' if current is None else 'update'} Joomla 4 core-markup styles")
            count += 1
        index_rel = f"{base}/index.php"
        entry = next((e for e in planned if e[0] == index_rel), None)
        src = entry[2] if entry else self.r.read_text(index_rel)
        if src is None or COMPAT_CSS_NAME in src:
            return count
        lines = ("$doc->addStyleSheet('media/system/css/joomla-fontawesome.min.css');  "
                 "// jmig: Joomla 4 icon font for core icon-* classes\n"
                 "$doc->addStyleSheet('templates/' . $this->template . '/css/" + COMPAT_CSS_NAME + "');  "
                 "// jmig: Joomla 4 core-markup styles\n")
        m = (re.search(r"^.*->addStyleSheet\([^;]*template\.css[^;]*\);[^\n]*\n", src, re.M)
             or list(re.finditer(r"^.*->addStyleSheet\([^;]*\);[^\n]*\n", src, re.M))[-1:] and
             list(re.finditer(r"^.*->addStyleSheet\([^;]*\);[^\n]*\n", src, re.M))[-1])
        if not m or "$doc" not in src:
            self._say(f"REVIEW {index_rel}: couldn't find where to load {COMPAT_CSS_NAME}; add it after template.css")
            return count
        new = src[:m.end()] + lines + src[m.end():]
        if self.apply:
            ok, err = self._php_syntax(new)
            if not ok:
                self._say(f"SKIP {index_rel}: adding the stylesheet lines wouldn't parse: {err}")
                return count
        if entry:
            planned[planned.index(entry)] = (index_rel, entry[1], new)
        else:
            planned.append((index_rel, src, new))
        self._say(f"{index_rel}: load joomla-fontawesome + {COMPAT_CSS_NAME} after template.css")
        return count + 1

    def _is_j3_template(self, base: str) -> bool:
        """Bootstrap 2 / IcoMoon era template (its CSS still references J3's media/jui assets)."""
        from .knowledge import COMPAT_CSS_NAME
        for p, _ in self.r.walk(f"{base}/css", maxdepth=1):
            if p.endswith(".css") and COMPAT_CSS_NAME not in p:
                txt = self.r.read_text(p) or ""
                if "IcoMoon" in txt or "media/jui/" in txt:
                    return True
        return False

    def _plan_generated_file(self, rel: str, content: str, planned: list, why: str) -> int:
        """Create (or refresh a jmig-generated) file; never overwrite a file someone wrote by hand."""
        from .knowledge import GENERATED_MARK
        current = self.r.read_text(rel)
        if current == content:
            return 0
        if current is not None and GENERATED_MARK not in current:
            self._say(f"REVIEW {rel}: exists and wasn't generated by jmig; leaving it alone ({why})")
            return 0
        if self.apply and rel.endswith(".php"):
            ok, err = self._php_syntax(content)
            if not ok:
                self._say(f"SKIP {rel}: generated code wouldn't parse: {err}")
                return 0
        planned.append((rel, current, content))
        self._say(f"{rel}: {'create' if current is None else 'update'} ({why})")
        return 1

    def _heading_compat_css(self, base: str) -> str:
        """J4 article titles are <h1> where J3 used <h2>: give them the template's own h2 look.
        Declarations are taken from the template CSS rules that style plain `h2` (cascade order, no @media)."""
        from .knowledge import COMPAT_CSS_NAME
        props = ("font-size", "line-height", "text-transform", "font-weight", "letter-spacing", "font-family", "color")
        decl: dict[str, str] = {}
        for p, _ in sorted(self.r.walk(f"{base}/css", maxdepth=1)):
            if not p.endswith(".css") or COMPAT_CSS_NAME in p or "font-awesome" in p:
                continue
            css = re.sub(r"/\*.*?\*/", "", self.r.read_text(p) or "", flags=re.S)
            css = re.sub(r"@media[^{]*\{(?:[^{}]*\{[^}]*\})*[^{}]*\}", "", css)  # drop @media blocks
            for sel, body in re.findall(r"([^{}]+)\{([^}]*)\}", css):
                if "h2" not in [x.strip() for x in sel.split(",")]:
                    continue
                for prop, val in re.findall(r"([\w-]+)\s*:\s*([^;]+)", body):
                    if prop.strip().lower() in props:
                        decl[prop.strip().lower()] = val.strip()
        if not decl:
            return ""
        body = " ".join(f"{k}: {v};" for k, v in decl.items())
        return ("\n/* Article titles: Joomla 4 renders them as <h1> where Joomla 3 used <h2>; "
                "use this template's h2 look (generated from its CSS). */\n"
                f".item-page > .page-header h1, .com-content-article .page-header h1 {{ {body} }}\n")

    def _plan_chromes(self, tpl: str, planned: list) -> int:
        """J3 module styles used by the template → J4 chrome layouts (module titles/wrappers come back)."""
        from .knowledge import CHROME_BRIDGE, CHROME_XHTML, GENERATED_MARK
        base = f"templates/{tpl}"
        index = next((e[2] for e in planned if e[0] == f"{base}/index.php"), None) or self.r.read_text(f"{base}/index.php") or ""
        styles = set(re.findall(r'<jdoc:include\s+type="modules?"[^>]*\bstyle="([\w-]+)"', index))
        core = {a.filename[:-4] for a in self.r.listdir("layouts/chromes") if a.filename.endswith(".php")}
        if not core:
            return 0  # Joomla 3: chromes still come from modChrome_* functions
        own = set(re.findall(r"function\s+modChrome_(\w+)\s*\(", self.r.read_text(f"{base}/html/modules.php") or ""))
        n = 0
        for style in sorted(styles - core):
            rel = f"{base}/html/layouts/chromes/{style}.php"
            if style in own:
                content = CHROME_BRIDGE.format(mark=GENERATED_MARK, style=style, template=tpl)
                why = f"J3 module style '{style}' → template's modChrome_{style}()"
            elif style == "xhtml":
                content = CHROME_XHTML.format(mark=GENERATED_MARK)
                why = "J3 built-in module style 'xhtml' (module titles)"
            else:
                self._say(f"REVIEW {base}/index.php: module style '{style}' has no Joomla 4 equivalent; modules render without a wrapper")
                continue
            n += self._plan_generated_file(rel, content, planned, why)
        return n

    def _plan_login_layout(self, base: str, planned: list) -> int:
        """J3 template: render mod_login with J3's markup (the template styles it; no show-password toggle)."""
        from .knowledge import GENERATED_MARK, LOGIN_J3_LAYOUT
        if not self.r.exists("modules/mod_login/src") or not self._is_j3_template(base):
            return 0  # not Joomla 4+, or not a Joomla 3 template
        return self._plan_generated_file(f"{base}/html/mod_login/default.php", LOGIN_J3_LAYOUT.format(mark=GENERATED_MARK),
                                         planned, "Joomla 3-style login form; no show-password toggle")

    def _plan_contact_tabs(self, base: str, planned: list) -> int:
        """J4 dropped the contact page's "tabs" display format. For J3 templates, generate an override from
        the installed core layout that renders its sections as J3 (Bootstrap 2) tabs when the contact's
        presentation_style is 'tabs', and exactly like core otherwise."""
        from .knowledge import GENERATED_MARK
        core_rel = "components/com_contact/tmpl/contact/default.php"
        if not self.r.exists(core_rel) or not self._is_j3_template(base):
            return 0
        core = self.r.read_text(core_rel) or ""
        new = contact_tabs_from_core(core, GENERATED_MARK)
        if new is None:
            self._say(f"REVIEW {core_rel}: layout structure not recognised; contact tabs not generated")
            return 0
        n = self._plan_generated_file(f"{base}/html/com_contact/contact/default.php", new, planned,
                                      "contact sections as Joomla 3 tabs (display format 'tabs')")
        if n:
            self.verify_paths.add("contact")
        return n

    def _ensure_jquery(self, base: str, index_src: str) -> tuple[str, bool]:
        """J3's bootstrap.framework pulled in jQuery; J4's doesn't. Request it if the template's JS needs it."""
        if re.search(r"jquery\.framework|['\"]jquery['\"]\s*\)", index_src, re.I):
            return index_src, False
        uses = False
        for rel, _ in self.r.walk(f"{base}/js", maxdepth=3):
            if rel.endswith(".js") and not rel.endswith(".min.js"):
                js = self.r.read_text(rel) or ""
                if "jQuery" in js or re.search(r"(?<![\w.])\$\(", js):
                    uses = True
                    break
        if not uses:
            return index_src, False
        line = "JHtml::_('jquery.framework');  // jmig: Joomla 4 no longer loads jQuery implicitly\n"
        m = (re.search(r"^[ \t]*(J?HTMLHelper|JHtml)::_\(\s*['\"]bootstrap\.framework['\"][^;]*\);", index_src, re.M)
             or re.search(r"^[ \t]*\$\w+->addScript\(", index_src, re.M))
        if not m:
            return index_src, False
        return index_src[:m.start()] + line + index_src[m.start():], True


def _remove_tree(remote: Remote, rel: str) -> None:
    import stat as _stat
    if not rel.strip("/").startswith("templates/") or rel.strip("/") == "templates":
        raise RuntimeError(f"refusing to delete {rel}: jmig only removes template folders it created")
    entries = sorted(remote.walk(rel), key=lambda e: e[0].count("/"), reverse=True)
    for path, a in entries:
        try:
            remote.sftp.rmdir(remote.path(path)) if _stat.S_ISDIR(a.st_mode or 0) else remote.remove(path)
        except OSError:
            pass
    try:
        remote.sftp.rmdir(remote.path(rel))
    except OSError:
        pass


def restore(remote: Remote, path: Path, apply: bool, log=print, api=None):
    data = json.loads(Path(path).read_text())
    for op in reversed(data["ops"]):
        if op["op"] == "api_plugin":
            log(f"{'APPLY ' if apply else 'DRYRUN'} API: plugin {op['id']} enabled ← {op['old']}")
            if apply:
                if api is None:
                    raise SystemExit("This undo record needs the API: re-run with --via api")
                api.set_plugin_enabled(op["id"], bool(op["old"]))
        elif op["op"] == "delete_row":
            log(f"{'APPLY ' if apply else 'DRYRUN'} delete {op['table']} row {op['key']}={op['id']} (created by jmig)")
            if apply:
                remote.execute(f"DELETE FROM {op['table']} WHERE `{op['key']}` = %s", (op["id"],))
        elif op["op"] == "delete":
            log(f"{'APPLY ' if apply else 'DRYRUN'} delete {op['path']} (created by jmig)"
                + (f" and folder(s) {', '.join(op.get('dirs', []))}" if op.get("dirs") else ""))
            if apply:
                try:
                    remote.remove(op["path"])
                except OSError:
                    pass
                for d in reversed(op.get("dirs", [])):
                    try:
                        remote.sftp.rmdir(remote.path(d))
                    except OSError:
                        pass  # not empty any more: leave it
        elif op["op"] == "delete_tree":
            log(f"{'APPLY ' if apply else 'DRYRUN'} delete folder {op['path']} and everything in it (created by jmig)")
            if apply:
                _remove_tree(remote, op["path"])
        elif op["op"] == "file":
            log(f"{'APPLY ' if apply else 'DRYRUN'} restore {op['path']} from {op['backup']}")
            if apply:
                remote.write_bytes(op["path"], Path(op["backup"]).read_bytes())
        elif op["op"] == "sql":
            log(f"{'APPLY ' if apply else 'DRYRUN'} {op.get('label', op['sql'])}")
            if apply:
                remote.execute(op["sql"])
        elif op["op"] == "update":
            log(f"{'APPLY ' if apply else 'DRYRUN'} {op['table']}.{op['col']} [{op['key']}={op['id']}] ← {op['old']!r}")
            if apply:
                remote.execute(f"UPDATE {op['table']} SET `{op['col']}` = %s WHERE `{op['key']}` = %s", (op["old"], op["id"]))
        elif op["op"] == "insert":
            cols = list(op["row"].keys())
            log(f"{'APPLY ' if apply else 'DRYRUN'} re-insert into {op['table']}: {op['row'].get('extension_id', '')}")
            if apply:
                remote.execute(f"INSERT INTO {op['table']} ({', '.join(f'`{c}`' for c in cols)}) "
                               f"VALUES ({', '.join(['%s'] * len(cols))})", tuple(op["row"][c] for c in cols))


def contact_tabs_from_core(core: str, mark: str, render: str | None = None) -> str | None:
    """Wrap the core contact layout's headed sections so they can render as tabs. None if unrecognised.
    `render` is the PHP that outputs the collected $jmigSections (default: Joomla 3 / Bootstrap 2 tabs)."""
    tok = re.compile(r"<\?php\s+if\s*\((?:[^()]|\([^()]*(?:\([^()]*\)[^()]*)*\))*\)\s*:\s*\?>|<\?php\s+endif;\s*\?>")
    # J4/J5: echo '<h3>' . Text::_('X') . '</h3>';   J6: echo '<' . $htag2 . '>' . Text::_('X') . '</' . $htag2 . '>';
    head_rx = re.compile(r"<\?php\s+echo\s+(?:'<h3>'|'<'\s*\.\s*\$\w+\s*\.\s*'>')\s*\.\s*Text::_\('(\w+)'\)\s*\.\s*"
                         r"(?:'</h3>'|'</'\s*\.\s*\$\w+\s*\.\s*'>');\s*\?>")
    start = core.find("show_info")
    if start < 0:
        return None
    start = core.rfind("<?php", 0, start)
    depth, blocks, open_at = 0, [], None
    for m in tok.finditer(core, start):
        if m.group(0).startswith("<?php if") or re.match(r"<\?php\s+if", m.group(0)):
            if depth == 0:
                open_at = m
            depth += 1
        else:
            depth -= 1
            if depth == 0 and open_at is not None:
                blocks.append((open_at.start(), open_at.end(), m.start(), m.end()))
            if depth < 0:
                return None
    if depth != 0 or not blocks:
        return None
    out, pos, headed = [], 0, 0
    for s0, s1, e0, e1 in blocks:
        body = core[s1:e0]
        h = head_rx.search(body)
        out.append(core[pos:s1])
        if h:
            headed += 1
            body = body[:h.start()] + body[h.end():]
            out.append(f"<?php ob_start(); ?>{body}<?php $jmigSections[] = ['{h.group(1)}', ob_get_clean()]; ?>")
        else:
            out.append(f"<?php ob_start(); ?>{body}<?php $jmigSections[] = [null, ob_get_clean()]; ?>")
        out.append(core[e0:e1])
        pos = e1
    if headed < 2:
        return None
    last_end = blocks[-1][3]
    render = render or BS2_TABS_RENDER

    body = "".join(out) + render + core[last_end:]
    # header + collector init right after the first `defined('_JEXEC')` line
    m = re.search(r"defined\('_JEXEC'\)\s*or\s*die;\s*\n", body)
    if not m:
        return None
    note = (f"/* {mark}: Joomla 3-style tabs for the contact page (Joomla 4 dropped the 'tabs' display format).\n"
            f"   Generated by jmig from this site's core com_contact layout; regenerated on each upgrade stage. */\n")
    body = body[:m.end()] + "\n$jmigSections = [];\n" + body[m.end():]
    return body.replace("<?php\n", "<?php\n" + note, 1)


BS2_TABS_RENDER = """
    <?php /* jmig: render the collected sections: J3 tabs for display format 'tabs', core look otherwise */ ?>
    <?php $jmigTabbed = ($tparams->get('presentation_style') === 'tabs'); $jmigTabId = 'jmig-contact-' . (int) $this->item->id; ?>
    <?php $jmigHeaded = array_values(array_filter($jmigSections, function ($s) { return $s[0] !== null; })); ?>
    <?php if ($jmigTabbed && count($jmigHeaded) > 1) : ?>
        <ul class="nav nav-tabs" data-jmig-tabs="<?php echo $jmigTabId; ?>">
            <?php foreach ($jmigHeaded as $i => $s) : ?>
                <li class="<?php echo $i === 0 ? 'active' : ''; ?>"><a href="#<?php echo $jmigTabId . '-' . $i; ?>"><?php echo Text::_($s[0]); ?></a></li>
            <?php endforeach; ?>
        </ul>
        <div class="tab-content" id="<?php echo $jmigTabId; ?>">
            <?php foreach ($jmigHeaded as $i => $s) : ?>
                <div class="tab-pane<?php echo $i === 0 ? ' active' : ''; ?>" id="<?php echo $jmigTabId . '-' . $i; ?>"><?php echo $s[1]; ?></div>
            <?php endforeach; ?>
        </div>
        <?php foreach ($jmigSections as $s) : if ($s[0] === null) { echo $s[1]; } endforeach; ?>
        <script>
        document.querySelectorAll('[data-jmig-tabs]').forEach(function (nav) {
            nav.addEventListener('click', function (e) {
                var a = e.target.closest('a[href^="#"]');
                if (!a) { return; }
                e.preventDefault();
                nav.querySelectorAll('li').forEach(function (li) { li.classList.remove('active'); });
                a.parentNode.classList.add('active');
                document.querySelectorAll('#' + nav.getAttribute('data-jmig-tabs') + ' > .tab-pane').forEach(function (p) {
                    p.classList.toggle('active', '#' + p.id === a.getAttribute('href'));
                });
            });
        });
        </script>
    <?php else : ?>
        <?php foreach ($jmigSections as $s) : ?>
            <?php $jmigH = isset($htag2) ? $htag2 : 'h3'; if ($s[0] !== null) { echo '<' . $jmigH . '>' . Text::_($s[0]) . '</' . $jmigH . '>'; } echo $s[1]; ?>
        <?php endforeach; ?>
    <?php endif; ?>
"""
