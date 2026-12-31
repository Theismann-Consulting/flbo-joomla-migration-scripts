"""Pre-flight / post-upgrade audit of a Joomla site (read-only, except --probe-php)."""
from __future__ import annotations

import json
import re
import stat
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from typing import Optional

import requests

from . import knowledge as K
from .config import Site, timestamp
from .remote import Remote, redact

LEVELS = ["BLOCKER", "WARN", "INFO", "OK"]


@dataclass
class Finding:
    level: str
    area: str
    title: str
    detail: list[str] = field(default_factory=list)
    action: str = ""


class Audit:
    def __init__(self, remote: Remote, site: Site, probe_php: bool = False,
                 check_update_sites: bool = False):
        self.r = remote
        self.site = site
        self.probe_php = probe_php
        self.check_update_sites = check_update_sites
        self.findings: list[Finding] = []
        self.facts: dict = {}
        self.major = 0
        self.next_target: Optional[str] = None
        self.tables: list[dict] = []
        self.extensions: list[dict] = []
        self.third_party: list[dict] = []
        self.orphans: list[dict] = []

    def add(self, level, area, title, detail=None, action=""):
        self.findings.append(Finding(level, area, title, list(detail or []), action))

    # ───────────────────────────────────────────────────────────────────────
    def run(self) -> None:
        steps = [
            self.check_version, self.check_config, self.check_paths, self.check_php,
            self.check_db_server, self.check_charset, self.check_schema,
            self.check_extensions, self.check_removed_api, self.check_templates, self.check_menus,
            self.check_captcha, self.check_modules, self.check_content, self.check_users,
            self.check_update_sites_fn, self.check_api, self.check_files,
        ]
        db_steps = {"check_db_server", "check_charset", "check_schema", "check_extensions", "check_templates",
                    "check_menus", "check_captcha", "check_modules", "check_removed_api", "check_content", "check_users", "check_update_sites_fn", "check_api"}
        db_ok = True
        try:
            self.r.scalar("SELECT 1")
        except Exception as exc:
            db_ok = False
            host = self.site.get("JMIG_DB_HOST") or self.r.joomla_config().get("host", "?")
            self.add("BLOCKER", "database", f"Cannot reach the database ({host}) from this machine",
                     [str(exc)[:300]],
                     "IONOS shared-hosting databases are usually only reachable from IONOS servers. "
                     "Database checks were skipped. Use the HTTP DB bridge (see README) or run from a host that can reach it.")
        for step in steps:
            if not db_ok and step.__name__ in db_steps:
                continue
            try:
                step()
            except Exception as exc:  # keep going; report the failure
                self.add("WARN", "audit", f"{step.__name__} failed: {type(exc).__name__}", [str(exc)[:500]])

    # ── version / plan ─────────────────────────────────────────────────────
    def check_version(self):
        v = self.r.joomla_version() or "unknown"
        self.facts["joomla_version"] = v
        self.major = int(v.split(".")[0]) if v[0].isdigit() else 0
        path = K.upgrade_path(v) if v != "unknown" else []
        self.facts["upgrade_path"] = path
        self.add("INFO", "version", f"Joomla {v} detected",
                 [f"Stage {i+1}: {s}" for i, s in enumerate(path)] or ["Already on the latest major."],
                 "Upgrade one stage at a time: back up, re-audit, snapshot and compare after each stage.")
        # The requirements set that governs the *next* major step.
        self.next_target = None
        for stage in path:
            for prefix, tgt in (("4.4", "4.4"), ("5.4", "5.4"), ("6", "6")):
                if stage.startswith(prefix):
                    self.next_target = tgt
                    break
            if self.next_target:
                break

    # ── configuration.php ──────────────────────────────────────────────────
    def check_config(self):
        cfg = self.r.joomla_config()
        self.facts["config"] = {k: v for k, v in redact(cfg).items() if k in {
            "dbtype", "dbprefix", "live_site", "force_ssl", "sef", "sef_rewrite", "sef_suffix",
            "caching", "cache_handler", "session_handler", "error_reporting", "debug",
            "tmp_path", "log_path", "gzip", "offline", "mailer", "behind_loadbalancer"}}
        if cfg.get("dbtype") == "mysql":
            self.add("BLOCKER", "config", "dbtype is 'mysql' (removed in PHP 7 / Joomla 4)",
                     action="Set $dbtype = 'mysqli' in configuration.php (Global Configuration → Server → Database Type).")
        else:
            self.add("OK", "config", f"Database driver: {cfg.get('dbtype')}")
        if cfg.get("live_site"):
            lvl = "WARN" if cfg["live_site"].startswith("http://") and self.site.url.startswith("https://") else "INFO"
            self.add(lvl, "config", f"$live_site is set: {cfg['live_site']}",
                     action="Usually best left empty. A wrong value breaks asset URLs after an upgrade or a move to HTTPS.")
        if cfg.get("cache_handler") not in (None, "", "file"):
            self.add("WARN", "config", f"cache_handler = {cfg.get('cache_handler')}",
                     action="Switch to 'file' during the upgrade (some cache handlers were removed in J4).")
        if cfg.get("session_handler") not in (None, "", "database", "filesystem", "none"):
            self.add("WARN", "config", f"session_handler = {cfg.get('session_handler')}",
                     action="Switch to 'database' during the upgrade.")
        if cfg.get("caching", "0") != "0":
            self.add("INFO", "config", "System cache is enabled", action="Turn caching off during each upgrade stage; re-enable after testing.")
        if cfg.get("sef_rewrite") == "1" and not self.r.exists(".htaccess"):
            self.add("BLOCKER", "config", "sef_rewrite=1 but no .htaccess", action="Rename htaccess.txt to .htaccess or disable URL rewriting.")

    def check_paths(self):
        cfg = self.r.joomla_config()
        for key in ("tmp_path", "log_path"):
            val = cfg.get(key, "")
            sp = self.r.server_to_sftp(val) if val else ""
            st = None
            if sp:
                try:
                    st = self.r.sftp.stat(sp)
                except (IOError, OSError):
                    st = None
            if st and stat.S_ISDIR(st.st_mode):
                self.add("OK", "paths", f"{key} exists ({val})")
            else:
                expected = {"tmp_path": "tmp", "log_path": "administrator/logs"}[key]
                self.add("BLOCKER", "paths", f"{key} does not exist on the server: {val or '(empty)'}",
                         [f"SFTP path checked: {sp or '-'}",
                          f"Server root: {self.r.server_root or 'unknown'} ({self.r.server_root_source})",
                          f"Expected: {(self.r.server_root or '<server root>')}{self.r.path(expected)}"],
                         "Fix before upgrading (Joomla Update writes there): `jmig <site> fix paths --apply`.")

    # ── PHP ───────────────────────────────────────────────────────────────
    def check_php(self):
        if not self.probe_php:
            hints = []
            ht = self.r.read_text(".htaccess") or ""
            for line in ht.splitlines():
                if re.search(r"(AddHandler|SetHandler|AddType).*php", line, re.I):
                    hints.append(line.strip())
            win = K.php_window(self.major, self.next_target)
            if win:
                lo, hi = win
                hints.append(f"PHP window for the {self.next_target} step: {'.'.join(map(str, lo))}"
                             + (f"–{'.'.join(map(str, hi))}" if hi else "+"))
            self.add("INFO", "php", "PHP version not probed",
                     hints + [f"Joomla 6 needs PHP {'.'.join(map(str, K.REQUIREMENTS['6']['php']))}+."],
                     "Re-run with --probe-php (uploads a one-time token-protected script, then deletes it), or check the IONOS control panel.")
            return
        info = self.r.php_probe(
            "echo json_encode(['php'=>PHP_VERSION,'sapi'=>PHP_SAPI,'dir'=>__DIR__,"
            "'ext'=>array_map('strtolower',get_loaded_extensions()),"
            "'ini'=>['memory_limit'=>ini_get('memory_limit'),'max_execution_time'=>ini_get('max_execution_time'),"
            "'upload_max_filesize'=>ini_get('upload_max_filesize'),'post_max_size'=>ini_get('post_max_size'),"
            "'output_buffering'=>ini_get('output_buffering')]]);")
        self.facts["php"] = info
        ver = tuple(int(x) for x in re.findall(r"\d+", info["php"])[:3])
        lines = [f"PHP {info['php']} ({info['sapi']})"] + [f"{k} = {v}" for k, v in info["ini"].items()]
        for tgt, req in K.REQUIREMENTS.items():
            ok = ver >= req["php"]
            lines.append(f"{'✔' if ok else '✘'} Joomla {tgt} needs PHP {'.'.join(map(str, req['php']))}+")
        lvl, action = "OK", ""
        win = K.php_window(self.major, self.next_target)
        cur_max = K.PHP_MAX_FOR_MAJOR.get(self.major)
        if cur_max and ver[:2] > cur_max:
            lvl = "WARN"
            action = (f"PHP {info['php']} is newer than Joomla {self.major} officially supports "
                      f"(≤ {'.'.join(map(str, cur_max))}). If the site works (check the snapshot for errors), "
                      "that's fine for running the upgrade.")
        if win:
            lo, hi = win
            fmt = lambda v: ".".join(map(str, v))  # noqa: E731
            lines.append(f"PHP window for the {self.next_target} step: {fmt(lo)}" + (f"–{fmt(hi)}" if hi else "+"))
            if hi and ver[:2] > hi:
                lvl = "WARN"
                action = (f"Joomla {self.next_target} supports PHP up to {fmt(hi)}. Set PHP to {fmt(hi)} in the IONOS "
                          f"panel for the {self.next_target} step, then raise it again at the next stage.")
            elif ver[:2] < lo:
                lvl = "BLOCKER"
                action = (f"Raise PHP to {fmt(hi) if hi else fmt(lo)} in the IONOS control panel, then upgrade to "
                          f"{self.next_target}." if not hi or hi >= lo else
                          f"No PHP version runs both J{self.major} and {self.next_target}; check the manual.")
            elif hi and ver[:2] < hi:
                lvl = "INFO" if lvl == "OK" else lvl
                action = action or (f"Optional: raise PHP to {fmt(hi)} (the highest J{self.major} tolerates) before "
                                    f"the {self.next_target} step, so the next stage needs fewer changes.")
        self.add(lvl, "php", f"PHP {info['php']}", lines, action)
        ext = set(info["ext"])
        missing = [e for e in K.PHP_EXTENSIONS_REQUIRED if e not in ext]
        missing += ["/".join(g) for g in K.PHP_EXTENSIONS_ONE_OF if not any(x in ext for x in g)]
        rec = [e for e in K.PHP_EXTENSIONS_RECOMMENDED if e not in ext]
        if missing:
            self.add("BLOCKER", "php", "Missing required PHP extensions", missing)
        if rec:
            self.add("INFO", "php", "Missing recommended PHP extensions", rec)
        mem = info["ini"].get("memory_limit", "")
        m = re.match(r"(\d+)([MG]?)", mem or "")
        if m and m.group(1) != "-1" and int(m.group(1)) * (1024 if m.group(2) == "G" else 1) < 256:
            self.add("WARN", "php", f"memory_limit is {mem}", action="256M+ recommended for upgrades.")

    # ── Database ───────────────────────────────────────────────────────────
    def check_db_server(self):
        v = self.r.scalar("SELECT VERSION()")
        self.facts["db_version"] = v
        is_maria = "mariadb" in v.lower()
        nums = tuple(int(x) for x in re.findall(r"\d+", v)[:3])
        kind = "mariadb" if is_maria else "mysql"
        lines = []
        worst = "OK"
        for tgt, req in K.REQUIREMENTS.items():
            ok = nums >= req[kind]
            lines.append(f"{'✔' if ok else '✘'} Joomla {tgt} needs {kind} {'.'.join(map(str, req[kind]))}+")
            if not ok:
                worst = "BLOCKER" if tgt == (self.next_target or "6") else ("WARN" if worst == "OK" else worst)
        self.add(worst, "database", f"{'MariaDB' if is_maria else 'MySQL'} {v}", lines,
                 "" if worst == "OK" else "Ask IONOS for a newer DB version, or create a new DB and move the data.")
        tables = self.r.query("SELECT TABLE_NAME, ENGINE, TABLE_COLLATION, TABLE_ROWS, DATA_LENGTH+INDEX_LENGTH AS size "
                              "FROM information_schema.TABLES WHERE TABLE_SCHEMA = DATABASE()")
        self.tables = tables
        prefix = self.r.prefix
        ours = [t for t in tables if t["TABLE_NAME"].startswith(prefix)]
        others = sorted({t["TABLE_NAME"].split("_")[0] + "_" for t in tables if not t["TABLE_NAME"].startswith(prefix)})
        size = sum(int(t["size"] or 0) for t in ours)
        self.facts["db_tables"] = len(ours)
        self.add("INFO", "database", f"{len(ours)} tables with prefix {prefix} ({size/1e6:.1f} MB)",
                 [f"Other prefixes in the same DB: {', '.join(others)}"] if others else [])
        myisam = [t["TABLE_NAME"] for t in ours if (t["ENGINE"] or "").lower() == "myisam"]
        if myisam:
            self.add("INFO", "database", f"{len(myisam)} MyISAM tables", myisam[:40],
                     "J4 converts core tables to InnoDB during the upgrade. Third-party MyISAM tables are fine, but InnoDB is preferred.")

    def check_charset(self):
        prefix = self.r.prefix
        ours = [t for t in getattr(self, "tables", []) if t["TABLE_NAME"].startswith(prefix)]
        non = [t for t in ours if t["TABLE_COLLATION"] and not t["TABLE_COLLATION"].startswith("utf8mb4")]
        core = [t for t in non if t["TABLE_NAME"][len(prefix):] in K.CORE_TABLES]
        third = [t for t in non if t not in core]
        conv = None
        if self.r.table_exists("#__utf8_conversion"):
            conv = self.r.scalar("SELECT converted FROM #__utf8_conversion")
        self.facts["utf8_conversion"] = conv
        self.facts["non_utf8mb4_third_party"] = [
            {"table": t["TABLE_NAME"], "collation": t["TABLE_COLLATION"]} for t in third]
        if core:
            self.add("BLOCKER" if self.major == 3 else "WARN", "database",
                     f"{len(core)} core tables are not utf8mb4",
                     [f"{t['TABLE_NAME']} ({t['TABLE_COLLATION']})" for t in core[:50]],
                     "J3.10: Extensions → Manage → Database → Fix; J4+: System → Database → Fix. "
                     "That runs Joomla's own utf8mb4 conversion of the core tables.")
        if third:
            self.add("WARN", "database", f"{len(third)} third-party tables are not utf8mb4",
                     [f"{t['TABLE_NAME']} ({t['TABLE_COLLATION']})" for t in third[:50]],
                     "Joomla's Database Fix doesn't touch these. jmig's utf8mb4 auto-heal converts them "
                     "(`jmig <site> fix utf8mb4 --apply --via db`, undo record kept).")
        if not non:
            self.add("OK", "database", "All tables are utf8mb4", [f"#__utf8_conversion.converted = {conv}"])

    def check_schema(self):
        rows = self.r.query("SELECT s.version_id FROM #__schemas s JOIN #__extensions e ON e.extension_id = s.extension_id "
                            "WHERE e.element = 'joomla' AND e.type = 'file'")  # files_joomla (id 700) holds the core schema
        db_ver = rows[0]["version_id"] if rows else None
        files = [a.filename[:-4] for a in self.r.listdir("administrator/components/com_admin/sql/updates/mysql")
                 if a.filename.endswith(".sql")]

        def key(v):
            return [int(x) if x.isdigit() else x for x in re.split(r"[.-]", v)]
        latest = max(files, key=key) if files else None
        if not db_ver:
            self.add("WARN", "database", "No core schema version recorded in #__schemas",
                     [f"Latest update file: {latest}"],
                     "Extensions → Manage → Database (J3) / System → Database (J4+) → Fix records it. Joomla Update relies on it.")
        elif latest and db_ver != latest:
            self.add("WARN", "database", f"Core schema version {db_ver} != latest update file {latest}",
                     action="Extensions → Manage → Database (J3) / System → Database (J4+) → Fix, then re-audit.")
        else:
            self.add("OK", "database", f"Core schema version {db_ver}")

    # ── Extensions ─────────────────────────────────────────────────────────
    def _ext_path(self, e) -> Optional[str]:
        t, el, f, c = e["type"], e["element"], e["folder"], int(e["client_id"])
        base = "administrator/" if c == 1 else ""
        return {
            "component": f"administrator/components/{el}",
            "module": f"{base}modules/{el}",
            "plugin": f"plugins/{f}/{el}",
            "template": f"{base}templates/{el}",
            "library": f"libraries/{el}",
            "language": f"{base}language/{el}",
            "file": None, "package": None,
        }.get(t)

    def check_removed_api(self):
        """Third-party plugins that call functions the next Joomla major removed."""
        nxt = self.major + 1
        if nxt not in K.REMOVED_API:
            return
        hits = scan_removed_api(self.r, nxt)
        self.facts["removed_api_plugins"] = hits
        if hits:
            self.add("BLOCKER", "extensions", f"{len(hits)} plugin(s) call functions Joomla {nxt} removed",
                     [f"[{h['extension_id']}] {h['folder']}/{h['element']}: {h['why']} ({h['file']})" for h in hits],
                     f"They would crash the site (and Joomla Update itself) on Joomla {nxt}. Update them to a "
                     f"Joomla {nxt} version. The 'removed-api' heal repairs isSite()/isAdmin() calls before the upgrade "
                     "and disables plugins it can't repair.")

    def check_extensions(self):
        rows = self.r.query("SELECT extension_id, name, type, element, folder, client_id, enabled, manifest_cache "
                            "FROM #__extensions ORDER BY type, element")
        third, orphans, langs = [], [], []
        for e in rows:
            try:
                mc = json.loads(e["manifest_cache"] or "{}") or {}
            except ValueError:
                mc = {}
            e["version"], e["author"] = mc.get("version", ""), mc.get("author", "")
            e["creationDate"] = mc.get("creationDate", "")
            core = int(e["extension_id"]) < 10000 or e["author"] in ("Joomla! Project", "Joomla Project")
            if e["type"] == "language" and e["element"] != "en-GB":
                langs.append(e)
            if core:
                continue
            third.append(e)
            p = self._ext_path(e)
            if p and not self.r.exists(p):
                orphans.append(e)
        self.extensions = rows
        self.third_party = third
        self.facts["third_party_extensions"] = [
            {k: e[k] for k in ("extension_id", "name", "type", "element", "folder", "client_id", "enabled", "version", "author")}
            for e in third]
        enabled = [e for e in third if int(e["enabled"]) == 1]
        lines = []
        for e in third:
            label = f"[{e['extension_id']}] {e['type']}:{(e['folder'] + '/') if e['folder'] else ''}{e['element']} "\
                    f"v{e['version'] or '?'} by {e['author'] or '?'} {'(enabled)' if int(e['enabled']) else '(disabled)'}"
            hint = K.EXTENSION_HINTS.get(e["element"]) or K.EXTENSION_HINTS.get(e["element"].replace("pkg_", "com_"))
            lines.append(label + (f"\n      → {hint}" if hint else ""))
        self.add("WARN" if enabled else "OK", "extensions",
                 f"{len(third)} third-party extensions ({len(enabled)} enabled)", lines,
                 "For each: update to its latest J3 version, confirm a J4+/J5+/J6 build exists, and disable it if not "
                 "(`jmig <site> fix disable-ext --id N --apply`). Uninstall anything unused.")
        for e in third:
            hint = K.EXTENSION_HINTS.get(e["element"], "")
            if "no official J4" in hint or "discontinued" in hint:
                self.add("BLOCKER", "extensions", f"{e['name']} ({e['element']}) has no J4+ version", [hint])
        if orphans:
            self.add("WARN", "extensions", f"{len(orphans)} extensions registered in the DB but missing on disk",
                     [f"[{e['extension_id']}] {e['type']}:{e['element']}" for e in orphans],
                     "Orphans can break the Pre-Update Check and Joomla Update. Remove them with "
                     "`jmig <site> fix remove-orphans --apply` (DB rows only).")
        self.orphans = orphans
        if langs:
            self.add("WARN", "extensions", "Non-English language packs installed",
                     [f"{e['element']} (client {e['client_id']}) v{e['version']}" for e in langs],
                     "Language packs must be reinstalled for each major version.")
        for e in rows:
            if (e["type"], e["element"]) in K.REMOVED_FEATURES and int(e["enabled"]) == 1:
                self.add("WARN", "extensions", f"{e['element']} is enabled",
                         [K.REMOVED_FEATURES[(e["type"], e["element"])]])
        if self.major >= 5:
            compat = [e for e in rows if e["type"] == "plugin" and e["folder"] == "behaviour" and "compat" in e["element"]]
            for e in compat:
                self.add("INFO", "extensions", f"Backward-compatibility plugin {e['element']}: "
                         f"{'enabled' if int(e['enabled']) else 'disabled'}",
                         action="Keep enabled until every extension and template has a native build for this version.")

    # ── Templates ──────────────────────────────────────────────────────────
    def check_templates(self):
        styles = self.r.query("SELECT id, template, client_id, home, title FROM #__template_styles")
        self.facts["template_styles"] = styles
        for client, label, j3core, j4core in ((0, "Site", K.J3_SITE_TEMPLATES, K.J4_SITE_TEMPLATES),
                                              (1, "Admin", K.J3_ADMIN_TEMPLATES, K.J4_ADMIN_TEMPLATES)):
            default = [s for s in styles if int(s["client_id"]) == client and str(s["home"]) == "1"]
            for s in default:
                t = s["template"]
                if t in j4core:
                    self.add("OK", "templates", f"{label} default template: {t}")
                elif client == 1 and t in j3core:
                    self.add("INFO", "templates", f"{label} template {t}: J4 switches to Atum automatically")
                elif client == 0:
                    kind = "core J3" if t in j3core else "custom/third-party"
                    lvl = "BLOCKER" if self.major == 3 else "WARN"
                    # J4+ templates ship a Web Asset manifest or are Cassiopeia children
                    xml = self.r.read_text(f"templates/{t}/templateDetails.xml") or ""
                    j4ready = (self.r.exists(f"templates/{t}/joomla.asset.json")
                               or "<inheritable>" in xml or "<parent>" in xml)
                    self.add("OK" if j4ready and self.major >= 4 else lvl, "templates",
                             f"Site default template: {t} ({kind}) [style {s['id']}: {s['title']}]",
                             [K.EXTENSION_HINTS.get(t, "")] if K.EXTENSION_HINTS.get(t) else [],
                             "J3 templates need repairs to run on J4+: jmig's template-compat heal does that after the J4 step. "
                             "Moving to a new template is per-site work (see site-migrations/).")
        menu_tpl = self.r.query("SELECT DISTINCT template_style_id FROM #__menu WHERE template_style_id > 0 AND client_id = 0")
        if menu_tpl:
            self.add("INFO", "templates", "Menu items assigned to specific template styles",
                     [f"style {m['template_style_id']}" for m in menu_tpl])
        overrides = []
        for d in self.r.listdir("templates"):
            if stat.S_ISDIR(d.st_mode or 0):
                html = f"templates/{d.filename}/html"
                if self.r.isdir(html):
                    files = [p for p, a in self.r.walk(html, maxdepth=4) if p.endswith(".php")]
                    if files:
                        overrides.append(f"{d.filename}: {len(files)} override files, e.g. "
                                         + ", ".join(p.split('/html/', 1)[1] for p in files[:6]))
        if overrides:
            self.add("WARN", "templates", "Template overrides present", overrides,
                     "J3 layout overrides (com_content etc.) are incompatible with J4+ markup/APIs. Recreate them in the new template.")

    # ── Menus & modules ────────────────────────────────────────────────────
    def check_menus(self):
        rows = self.r.query("SELECT m.id, m.title, m.link, m.published, m.component_id, e.element, e.enabled "
                            "FROM #__menu m LEFT JOIN #__extensions e ON e.extension_id = m.component_id "
                            "WHERE m.client_id = 0 AND m.type = 'component' AND m.published >= 0")
        broken, search, tp = [], [], Counter()
        third_ids = {int(e["extension_id"]) for e in getattr(self, "third_party", [])}
        for m in rows:
            if m["element"] is None or not m["enabled"]:
                broken.append(f"[{m['id']}] {m['title']} → {m['link']}")
            if "option=com_search" in (m["link"] or ""):
                search.append(f"[{m['id']}] {m['title']}")
            if int(m["component_id"] or 0) in third_ids:
                tp[m["element"]] += 1
        self.add("INFO", "menus", f"{len(rows)} published/unpublished site menu items (component type)")
        if broken:
            self.add("WARN", "menus", f"{len(broken)} menu items point to missing/disabled components", broken[:60],
                     "Trash or fix these before upgrading; they 404 after the upgrade.")
        if search:
            self.add("WARN", "menus", "Menu items use com_search (removed in J5)", search,
                     "Change them to Smart Search → Search after enabling and indexing Smart Search.")
        if tp:
            self.add("INFO", "menus", "Menu items depending on third-party components",
                     [f"{k}: {v}" for k, v in tp.most_common()])

    def check_captcha(self):
        """Forms whose captcha names a plugin that isn't installed and enabled show an empty, required Captcha
        field, so visitors can't send them (e.g. Joomla 3's 'recaptcha' plugin is gone by Joomla 6)."""
        plugins = {r_["element"]: int(r_["enabled"]) for r_ in
                   self.r.query("SELECT element, enabled FROM #__extensions WHERE type = 'plugin' AND folder = 'captcha'")}
        usable = sorted(p for p, on in plugins.items() if on)
        global_cap = (self.r.joomla_config().get("captcha") or "0").strip()
        wanted = {"Global Configuration → Site → Default Captcha": global_cap}
        for row in self.r.query("SELECT element, params FROM #__extensions WHERE type = 'component' "
                                "AND element IN ('com_contact', 'com_users')"):
            try:
                cap = (json.loads(row["params"] or "{}") or {}).get("captcha")
            except ValueError:
                continue
            if cap not in (None, ""):  # "" = use the global default
                wanted[f"{row['element']} Options → Captcha"] = str(cap)
        bad = [f"{where}: '{cap}' ({'disabled' if cap in plugins else 'not installed'})"
               for where, cap in wanted.items() if cap not in ("0", "") and plugins.get(cap) != 1]
        if bad:
            self.add("BLOCKER" if self.major >= 4 else "WARN", "captcha",
                     "Captcha set to a plugin that isn't available: contact/registration forms show an empty "
                     "required Captcha field", bad + [f"usable captcha plugins: {', '.join(usable) or 'none'}"],
                     "Pick an enabled captcha (or None) in the setting(s) above, then test-send a contact form.")
        elif global_cap not in ("0", ""):
            self.add("OK", "captcha", f"Default captcha '{global_cap}' is installed and enabled")

    def check_modules(self):
        rows = self.r.query("SELECT module, position, COUNT(*) AS n FROM #__modules WHERE client_id = 0 AND published = 1 "
                            "GROUP BY module, position ORDER BY module")
        by_mod, positions = Counter(), Counter()
        for r in rows:
            by_mod[r["module"]] += r["n"]
            positions[r["position"] or "(none)"] += r["n"]
        core_mods = {e["element"] for e in getattr(self, "extensions", []) if e["type"] == "module"
                     and e not in getattr(self, "third_party", [])}
        tp = [f"{m}: {n}" for m, n in by_mod.items() if m not in core_mods]
        self.facts["module_types"] = dict(by_mod)
        self.add("INFO", "modules", f"{sum(by_mod.values())} published site modules",
                 [f"positions used: {', '.join(f'{p}({n})' for p, n in positions.most_common())}",
                  f"Cassiopeia positions: {', '.join(K.CASSIOPEIA_POSITIONS)}"],
                 "If you switch templates, remap module positions (record the current positions now).")
        if tp:
            self.add("WARN", "modules", "Third-party module types in use", tp)
        if by_mod.get("mod_search"):
            self.add("WARN", "modules", f"mod_search used {by_mod['mod_search']}x (removed in J5)",
                     action="Replace with Smart Search module (mod_finder).")

    # ── Content ────────────────────────────────────────────────────────────
    TAG_RE = re.compile(r"\{(?!/)([a-zA-Z][\w-]{1,40})(?=[\s}|=])")
    PATTERNS = {
        "inline <script>": re.compile(r"<script\b", re.I),
        "PHP code in content": re.compile(r"<\?php|\{source\}|\{php\}", re.I),
        "mootools reference": re.compile(r"mootools", re.I),
        "http:// image (mixed content)": re.compile(r"<img[^>]+src=[\"']http://", re.I),
        "link to com_search": re.compile(r"option=com_search"),
        "absolute link to this site": None,  # filled at runtime
    }

    def check_content(self):
        host = re.sub(r"^https?://", "", self.site.url)
        pats = dict(self.PATTERNS)
        pats["absolute link to this site"] = re.compile(rf"https?://{re.escape(host)}", re.I)
        tags: dict[str, list] = defaultdict(list)
        hits: dict[str, list] = defaultdict(list)

        def scan(kind, ident, text):
            if not text:
                return
            for t in set(self.TAG_RE.findall(text)):
                if t.lower() not in K.CORE_CONTENT_TAGS:
                    tags[t.lower()].append(f"{kind}{ident}")
            for label, rx in pats.items():
                if rx.search(text):
                    hits[label].append(f"{kind}{ident}")

        for row in self.r.query("SELECT id, introtext, `fulltext` FROM #__content WHERE state >= 0"):
            scan("article ", row["id"], (row["introtext"] or "") + (row["fulltext"] or ""))
        for row in self.r.query("SELECT id, content FROM #__modules WHERE published >= 0 AND module = 'mod_custom'"):
            scan("module ", row["id"], row["content"])
        self.facts["content_tags"] = {t: len(ids) for t, ids in tags.items()}
        n_articles = self.r.scalar("SELECT COUNT(*) FROM #__content WHERE state >= 0")
        self.facts["articles"] = n_articles
        self.add("INFO", "content", f"{n_articles} articles scanned")
        if tags:
            lines = [f"{{{t}}}: {len(ids)} items, e.g. {', '.join(map(str, ids[:5]))}"
                     for t, ids in sorted(tags.items(), key=lambda kv: -len(kv[1]))]
            self.add("WARN", "content", "Plugin tags in content (from third-party content plugins)", lines,
                     "Each tag needs a J4+/J6-compatible plugin, or it shows up as raw text. "
                     "Some may be false positives from inline JS/CSS.")
        for label, ids in hits.items():
            self.add("INFO" if label.startswith("absolute") else "WARN", "content",
                     f"{label}: {len(ids)} items", [", ".join(map(str, ids[:25]))])

    def check_users(self):
        rows = self.r.query("SELECT password, block, lastvisitDate FROM #__users")
        kinds = Counter()
        for u in rows:
            p = u["password"] or ""
            kinds["bcrypt" if p.startswith("$2y$") else "argon2" if p.startswith("$argon2")
                  else "legacy md5/salted" if re.match(r"^[0-9a-f]{32}(:\w+)?$", p) else "other"] += 1
        supers = self.r.scalar("SELECT COUNT(DISTINCT m.user_id) FROM #__user_usergroup_map m "
                               "JOIN #__users u ON u.id = m.user_id WHERE m.group_id = 8 AND u.block = 0")
        self.add("INFO", "users", f"{len(rows)} users ({sum(1 for u in rows if u['block'])} blocked), {supers} active Super Users",
                 [f"password hashes: {dict(kinds)}"])
        if kinds.get("legacy md5/salted"):
            self.add("WARN", "users", f"{kinds['legacy md5/salted']} users have legacy MD5 password hashes",
                     action="J4+ may not accept very old hashes. These users may need a password reset.")

    def check_update_sites_fn(self):
        rows = self.r.query("SELECT update_site_id, name, location, enabled FROM #__update_sites ORDER BY name")
        core = [r for r in rows if "update.joomla.org" in (r["location"] or "") and "core" in (r["location"] or "")]
        self.add("INFO", "updates", f"{len(rows)} update sites",
                 [f"core: {c['location']} ({'enabled' if c['enabled'] else 'disabled'})" for c in core],
                 "J3→J4: use the J3.10 Joomla Update 'Pre-Update Check' tab, then set the update channel to 'Joomla Next' "
                 "or 'Upload & Update' the 4.4 Update Package.")
        if not self.check_update_sites:
            return
        bad = []
        for r in rows:
            if not r["enabled"] or not r["location"]:
                continue
            try:
                resp = requests.get(r["location"], timeout=10, stream=True)
                if resp.status_code >= 400:
                    bad.append(f"[{r['update_site_id']}] {r['name']}: HTTP {resp.status_code} {r['location']}")
            except requests.RequestException as exc:
                bad.append(f"[{r['update_site_id']}] {r['name']}: {type(exc).__name__} {r['location']}")
        if bad:
            self.add("WARN", "updates", f"{len(bad)} enabled update sites are unreachable", bad,
                     "Slow or broken update sites stall Joomla Update. Disable them: `jmig <site> fix disable-update-sites --apply`.")
        self.facts["bad_update_sites"] = bad

    # ── Web Services API / automated updates (J4+) ─────────────────────────
    def check_api(self):
        if self.major < 4:
            self.add("INFO", "api", "Joomla 3 has no Web Services API",
                     action="After the J4 step, enable the API plugins and create a token for `--via api` (the audit will check).")
            return
        plugs = self.r.query("SELECT extension_id, folder, element, enabled FROM #__extensions "
                             "WHERE type = 'plugin' AND (folder IN ('webservices', 'api-authentication') "
                             "OR (folder = 'user' AND element = 'token'))")
        need = {("api-authentication", "token"): "API Authentication - Web Services Joomla Token",
                ("user", "token"): "User - Joomla API Token",
                ("webservices", "plugins"): "Web Services - Plugins (used by fix disable-ext --via api)",
                ("webservices", "installer"): "Web Services - Installer (extension listing)"}
        have = {(p["folder"], p["element"]): p for p in plugs}
        lines, missing = [], []
        for key, label in need.items():
            p = have.get(key)
            state = "missing" if not p else ("enabled" if int(p["enabled"]) else "disabled")
            lines.append(f"{label}: {state}" + (f" [id {p['extension_id']}]" if p else ""))
            if state != "enabled":
                missing.append(label)
        tokens = self.r.scalar("SELECT COUNT(*) FROM #__user_profiles t JOIN #__user_profiles e "
                               "ON e.user_id = t.user_id AND e.profile_key = 'joomlatoken.enabled' AND e.profile_value = '1' "
                               "WHERE t.profile_key = 'joomlatoken.token'") or 0
        lines.append(f"users with an enabled API token: {tokens}")
        self.add("OK" if not missing and tokens else "WARN", "api", "Web Services API readiness", lines,
                 "" if not missing and tokens else
                 "These are core plugins: enable them under System → Plugins, then create a token for a dedicated "
                 "migration user (Users → Edit → Joomla API Token). Put it in sites/<site>.env as JMIG_API_TOKEN.")
        if self.major >= 6 or (self.major == 5 and self.facts.get("joomla_version", "").startswith("5.4")):
            params = self.r.scalar("SELECT params FROM #__extensions WHERE element = 'com_joomlaupdate' AND type = 'component'")
            try:
                auto = {k: v for k, v in (json.loads(params or "{}") or {}).items() if "auto" in k.lower()}
            except ValueError:
                auto = {}
            final = self.major >= 6
            self.add("INFO", "updates", "Automated core updates" + (" (final version reached)" if final else ""),
                     [f"com_joomlaupdate settings: {auto or 'no auto-update keys found'}"],
                     "Enable automated core updates now (System → Global Configuration → Joomla Update)."
                     if final else "Leave automated updates off until the site is on Joomla 6.")

    # ── Files ──────────────────────────────────────────────────────────────
    def check_files(self):
        if self.r.isdir("installation"):
            self.add("BLOCKER", "files", "installation/ directory exists", action="Delete it (security risk; also confuses upgrades).")
        sizes = []
        for d in ("tmp", "cache", "administrator/cache", "administrator/logs",
                  "administrator/components/com_akeeba/backup", "administrator/components/com_akeebabackup/backup"):
            if self.r.isdir(d):
                b, n = self.r.du(d)
                sizes.append((d, b, n))
        lines = [f"{d}: {b/1e6:.1f} MB in {n} files" for d, b, n in sizes]
        big = [d for d, b, _ in sizes if b > 200e6]
        self.add("WARN" if big else "INFO", "files", "Working directories", lines,
                 "Clear tmp/cache before upgrading (`jmig <site> fix clear-cache --apply`). Move local Akeeba archives off the server." if big else "")
        root = sorted(a.filename for a in self.r.listdir(""))
        j3_root = {"administrator", "bin", "cache", "cli", "components", "images", "includes", "language", "layouts",
                   "libraries", "media", "modules", "plugins", "templates", "tmp", "api", "configuration.php",
                   "htaccess.txt", ".htaccess", "index.php", "LICENSE.txt", "README.txt", "robots.txt", "robots.txt.dist",
                   "web.config.txt", "index.html"}
        extra = [f for f in root if f not in j3_root]
        if extra:
            self.add("INFO", "files", "Non-core items in the web root", extra,
                     "Check these aren't needed by the site (or are leftovers like old backups or *.zip files).")

    # ── output ─────────────────────────────────────────────────────────────
    def summary(self) -> Counter:
        return Counter(f.level for f in self.findings)

    def to_markdown(self) -> str:
        c = self.summary()
        out = [f"# Joomla migration audit: {self.site.name}", "",
               f"- Site: {self.site.url}", f"- Generated: {timestamp()}",
               f"- Joomla: {self.facts.get('joomla_version')}", f"- Database: {self.facts.get('db_version')}",
               f"- PHP: {self.facts.get('php', {}).get('php', 'not probed')}",
               f"- Findings: " + ", ".join(f"{lvl} {c.get(lvl, 0)}" for lvl in LEVELS), ""]
        if self.facts.get("upgrade_path"):
            out += ["## Upgrade path", ""] + [f"{i+1}. {s}" for i, s in enumerate(self.facts["upgrade_path"])] + [""]
        for lvl in LEVELS:
            items = [f for f in self.findings if f.level == lvl]
            if not items:
                continue
            out += [f"## {lvl}", ""]
            for f in items:
                out.append(f"### [{f.area}] {f.title}")
                for d in f.detail:
                    out.append(f"- {d}")
                if f.action:
                    out.append(f"\n**Action:** {f.action}")
                out.append("")
        return "\n".join(out)

    def to_json(self) -> str:
        return json.dumps({"site": self.site.name, "facts": self.facts,
                           "findings": [asdict(f) for f in self.findings]}, indent=2, default=str)


def save(au: "Audit", site: Site, label: str | None = None):
    """Write the audit's markdown + JSON report; returns (md_path, json_path)."""
    stem = f"audit-{timestamp()}" + (f"-{label}" if label else "")
    md = site.subdir("audits") / f"{stem}.md"
    js = site.subdir("audits") / f"{stem}.json"
    md.write_text(au.to_markdown())
    js.write_text(au.to_json())
    return md, js


def scan_removed_api(remote, major: int) -> list[dict]:
    """Enabled third-party plugins whose PHP calls something Joomla `major` removed (unguarded calls only)."""
    import stat
    rules = [(re.compile(rx), why) for rx, why in K.REMOVED_API.get(major, [])]
    if not rules:
        return []
    rows = remote.query("SELECT extension_id, folder, element, manifest_cache FROM #__extensions "
                        "WHERE type = 'plugin' AND enabled = 1 AND extension_id >= 10000")
    out = []
    for e in rows:
        if '"Joomla! Project"' in (e.get("manifest_cache") or ""):
            continue
        found: dict[str, list] = {}

        def walk(rel: str, depth: int = 0) -> None:
            try:
                items = remote.listdir(rel)
            except Exception:
                return
            for a in items:
                p = f"{rel}/{a.filename}"
                if stat.S_ISDIR(a.st_mode):
                    if depth < 3:
                        walk(p, depth + 1)
                elif a.filename.endswith(".php"):
                    for line in (remote.read_text(p) or "").splitlines():
                        if any(g in line for g in K.REMOVED_API_GUARDS):
                            continue
                        for rx, why in rules:
                            if rx.search(line) and p not in found.setdefault(why, []):
                                found[why].append(p)

        walk(f"plugins/{e['folder']}/{e['element']}")
        if found:
            files = sorted({f for fs in found.values() for f in fs})
            out.append({"extension_id": int(e["extension_id"]), "folder": e["folder"], "element": e["element"],
                        "why": ", ".join(found), "file": files[0], "files": files,
                        "repairable": all(w in K.REMOVED_API_REPAIRS for w in found)})
    return out
