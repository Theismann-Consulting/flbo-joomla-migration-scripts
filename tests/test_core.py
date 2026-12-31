"""Offline tests for jmig's core logic (no server needed).

    pipenv install --dev && pipenv run pytest -q
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from jmig import knowledge as K
from jmig import schema as SC
from jmig import visual as V
from jmig.fixes import Fixer, contact_tabs_from_core
from jmig.pipeline import reached, stage_for
from jmig.remote import parse_joomla_config

FIX = Path(__file__).parent / "fixtures"


# ── upgrade path / requirements ──────────────────────────────────────────────────
@pytest.mark.parametrize("version,stages", [
    ("3.10.12", ["4.4.x (latest)", "5.4.x (latest)", "6.x (latest)"]),
    ("4.4.14", ["5.4.x (latest)", "6.x (latest)"]),
    ("5.4.11", ["6.x (latest)"]),
    ("6.2.1", []),
])
def test_upgrade_path(version, stages):
    assert K.upgrade_path(version) == stages


@pytest.mark.parametrize("version,stage", [("3.9.24", "3.10"), ("3.10.12", "4.4"), ("4.2.0", "4.4"), ("4.4.14", "5.4"),
                                           ("5.1.0", "5.4"), ("5.4.11", "6"), ("6.2.1", None)])
def test_stage_for(version, stage):
    assert stage_for(version) == stage


def test_reached():
    assert reached("4.4.14", "4.4") and reached("5.4.11", "5.4") and reached("6.2.1", "6")
    assert not reached("3.10.12", "4.4") and not reached("4.4.14", "5.4")


def test_php_window_uses_the_version_being_installed():
    assert K.php_window(3, "4.4") == ((7, 2), (8, 3))
    assert K.php_window(4, "5.4") == ((8, 1), (8, 4))
    assert K.php_window(5, "6") == ((8, 3), None)


def test_parse_joomla_config_handles_quotes_and_numbers():
    cfg = parse_joomla_config("public $tmp_path = '/a/b';\npublic $caching = 0;\npublic $password = 'it\\'s';")
    assert cfg == {"tmp_path": "/a/b", "caching": "0", "password": "it's"}


# ── SQL splitting / prefix replacement / update-log parsing (schema-resume) ───────────
def test_split_sql_respects_quotes_comments_and_prefix():
    sql = ("INSERT INTO `#__a` (`x`) VALUES ('a;b', \"c;d\", 'it\\'s; ok');\n"
           "-- comment; with semicolon\n"
           "/** CAN FAIL **/ALTER TABLE `#__b` ADD COLUMN `y` int;\n"
           "DELETE FROM #__c WHERE id = 1;\n")
    st = SC.split_sql(sql)
    assert len(st) == 3
    assert st[0].endswith("'it\\'s; ok')")
    assert st[1].startswith("/** CAN FAIL **/")
    assert st[2] == "DELETE FROM #__c WHERE id = 1"  # unquoted #__ is a prefix, not a comment


def test_replace_prefix_skips_quoted_strings():
    assert SC.replace_prefix("UPDATE `#__c` SET v = '#__keep'", "jos_") == "UPDATE `jos_c` SET v = '#__keep'"


class _FakeRemote:
    def __init__(self, files):
        self.files = files

    def listdir(self, d):
        class A:
            def __init__(self, n):
                self.filename = n
        return [A(f.rsplit("/", 1)[1]) for f in self.files if f.rsplit("/", 1)[0] == d]

    def read_text(self, p):
        return self.files.get(p)


def test_last_session_reads_rotated_log_and_counts_the_failed_statement():
    log = (FIX / "joomla_update_failed.log").read_text()
    r = _FakeRemote({"administrator/logs/1.joomla_update.php": log, "administrator/logs/joomla_update.php": ""})
    s = SC.last_session(r)
    assert s.incomplete and s.errors and s.old_version.startswith("4.4.14")
    assert s.last_file == "5.0.0-2023-09-02"
    # Joomla logs "Ran query" before executing: 2 logged, the 2nd failed → 1 done (resume() subtracts 1)
    assert s.ran["5.0.0-2023-09-02"] == 2


# ── template-compat code rules ───────────────────────────────────────────────────
J3_TEMPLATE_CODE = """<?php
$sitename = $app->getCfg('sitename');
$doc->addStyleSheet('templates/system/css/general.css');
JHtml::_('behavior.framework', true);
$aliasToId = $item->params->get('aliasoptions');
"""


def _rules(rel, text):
    fx = Fixer.__new__(Fixer)
    return fx._apply_template_rules(rel, "templates/t", text)


def test_template_rules_fix_known_j3_breaks():
    out, fixes, _ = _rules("templates/t/html/mod_menu/mainmenu.php", J3_TEMPLATE_CODE)
    assert "$app->get('sitename')" in out
    assert "$item->getParams()->get('aliasoptions')" in out
    assert "/* jmig: file removed in Joomla 4:" in out and "/* jmig: removed for Joomla 4" in out
    assert len(fixes) == 4


def test_template_rules_are_idempotent():
    once, _, _ = _rules("templates/t/html/mod_menu/mainmenu.php", J3_TEMPLATE_CODE)
    twice, fixes, _ = _rules("templates/t/html/mod_menu/mainmenu.php", once)
    assert twice == once and fixes == []  # a second pass must never nest comments (that broke a site once)


def test_template_rules_respect_context():
    article = "<?php echo $item->params->get('show_title'); ?>"  # article $item->params is public in J4: keep
    assert _rules("templates/t/html/com_content/article/default.php", article)[0] == article


# ── contact tabs generated from the core layout ─────────────────────────────────────
@pytest.mark.parametrize("fixture,headed", [("com_contact_default_j4.php", 5), ("com_contact_default_j6.php", 6)])
def test_contact_tabs_generated_from_core(fixture, headed):
    out = contact_tabs_from_core((FIX / fixture).read_text(), K.GENERATED_MARK)
    assert out is not None and K.GENERATED_MARK in out
    assert len(re.findall(r"\$jmigSections\[\] = \['", out)) == headed
    assert "presentation_style" in out  # tabs only when the display format is "tabs"


def test_contact_tabs_custom_render():
    out = contact_tabs_from_core((FIX / "com_contact_default_j6.php").read_text(), "m", render="\n<?php /* CUSTOM */ ?>\n")
    assert "/* CUSTOM */" in out


def test_contact_tabs_unrecognised_layout_is_refused():
    assert contact_tabs_from_core("<?php echo 'nothing to see';", "m") is None


# ── visual verdicts ──────────────────────────────────────────────────────────────
BASE = {"status": 200, "headings": ["welcome!", "login"], "inputs": ["password", "username"],
        "images": ["/images/site logo.png"], "text": "Hello world " * 50, "style_issues": [], "js_errors": []}


def test_judge_ok_when_equivalent_including_url_encoded_images():
    cur = dict(BASE, images=["/images/site%20logo.png"], headings=["welcome! (dev)", "login"])
    assert V.judge(BASE, cur)[0] == "OK"


@pytest.mark.parametrize("change,needle", [
    ({"status": 500}, "HTTP"),
    ({"headings": ["welcome!"]}, "missing headings"),
    ({"inputs": ["username"]}, "missing form fields"),
    ({"js_errors": ["Uncaught ReferenceError: jQuery is not defined"]}, "JS error"),
    ({"style_issues": ["'visually-hidden' is used but no stylesheet defines it"]}, "unstyled markup"),
])
def test_judge_flags_problems(change, needle):
    verdict, reasons = V.judge(BASE, dict(BASE, **change))
    assert verdict == "PROBLEM" and any(needle in r for r in reasons)


def test_snapshot_paths_are_relative_to_site_root():
    snap = {"pages": {"https://x.org/sub/index.php/a": {"status": 200, "ctype": "text/html"},
                      "https://x.org/sub/": {"status": 200, "ctype": "text/html"},
                      "https://x.org/sub/broken": {"status": 500, "ctype": "text/html"}}}
    assert V.site_paths(snap, "https://x.org/sub") == ["/", "/index.php/a"]


def test_example_site_migration_settings_are_consistent():
    import importlib.util
    spec = importlib.util.spec_from_file_location("example_migrate", Path(__file__).parent.parent / "site-migrations/example/migrate.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    S = mod.SETTINGS
    xml = (Path(__file__).parent.parent / "site-migrations/example/template/templateDetails.xml").read_text()
    assert f"<name>{S['template']}</name>" in xml and "<parent>cassiopeia</parent>" in xml
    declared = set(re.findall(r"<position>([\w-]+)</position>", xml))
    used = set(S["positions"].values()) | set(S["position_by_module"].values()) | {S["footer_module"]["position"]}
    assert used <= declared, f"positions not declared in templateDetails.xml: {used - declared}"
    json.dumps(S)  # plain data


def test_new_site_position_guesses_cover_protostar_and_custom():
    import importlib.util
    spec = importlib.util.spec_from_file_location("new_site", Path(__file__).parent.parent / "site-migrations/tools/new_site.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    P = mod.KNOWN_POSITIONS
    assert P["position-7"] == "sidebar-right" and P["position-8"] == "sidebar-left" and P["position-1"] == "menu"
    assert P["left"] == "sidebar-left" and P["bodytop"] == "main-top" and P["top"] == "below-top"


# ── DB bridge hardening ────────────────────────────────────────────────────────────
def test_bridge_refuses_plain_http():
    from jmig.bridge import Bridge
    from jmig.config import Site

    class NoServer:
        site = Site(name="x", env={"JMIG_SITE_URL": "http://example.org"})

        def __getattr__(self, name):
            raise AssertionError("the server must not be touched")
    with pytest.raises(SystemExit, match="refusing"):
        Bridge(NoServer()).deploy()


def test_bridge_php_has_ip_lock_and_readonly_transaction():
    from jmig.bridge import PHP
    php = PHP % {"hash": "h", "exp": 1, "write": "false", "ip": "198.51.100.7"}
    assert "$IP = '198.51.100.7'" in php and "REMOTE_ADDR" in php
    assert "START TRANSACTION READ ONLY" in php and "ROLLBACK" in php
    assert "OUTFILE|DUMPFILE" in php and "LOAD_FILE" in php
    assert "hash_equals" in php


def test_parse_session_joomla3_log_without_started_by_and_stalled_finalise():
    lines = [
        "2026-12-07T16:11:56+00:00\tINFO 203.0.113.10\tupdate\tStarting installation of new version.",
        "2026-12-07T16:12:02+00:00\tINFO 203.0.113.10\tupdate\tFinalising installation.",
        "2026-12-07T16:12:04+00:00\tINFO 203.0.113.10\tupdate\tUpdate to version 3.10.12 is complete.",
        "2026-12-07T16:27:10+00:00\tINFO 203.0.113.10\tupdate\tStarting installation of new version.",
    ]
    s = SC.parse_session(lines)
    assert s.started.startswith("2026-12-07T16:27:10")
    assert not s.finalising and not s.complete_line and s.last_time.startswith("2026-12-07T16:27:10")
    first = SC.parse_session(lines[:3])
    assert first.finalising and first.complete_line and first.new_version == "3.10.12"


def test_removed_api_rules_skip_guarded_calls():
    import re
    rules = [(re.compile(rx), why) for rx, why in K.REMOVED_API[4]]
    hit = "if ($app->isSite()) {"
    guarded = "$site = method_exists($app, 'isClient') ? $app->isClient('site') : $app->isSite();"
    assert any(rx.search(hit) for rx, _ in rules)
    assert any(g in guarded for g in K.REMOVED_API_GUARDS)


def test_inplace_history_keeps_the_first_op_per_file(tmp_path):
    import json as _json
    from jmig.fixes import Fixer

    class FakeSite:
        name = "mysite-dev"

        def subdir(self, name):
            d = tmp_path / name
            d.mkdir(exist_ok=True)
            return d

        def get(self, key, default=""):
            return default

    changes = FakeSite().subdir("changes")
    (changes / "20260101-100000-template-compat.json").write_text(_json.dumps({"ops": [
        {"op": "file", "path": "templates/tpl/index.php", "backup": "/b/1/index.php"},
        {"op": "delete", "path": "templates/tpl/css/jmig-j4-compat.css", "dirs": []},
        {"op": "file", "path": "templates/other/index.php", "backup": "/b/1/other.php"}]}))
    (changes / "20260102-100000-template-compat.json").write_text(_json.dumps({"ops": [
        {"op": "file", "path": "templates/tpl/index.php", "backup": "/b/2/index.php"}]}))
    h = Fixer(None, FakeSite(), apply=False, log=lambda m: None)._inplace_history("tpl")
    assert h["templates/tpl/index.php"]["backup"] == "/b/1/index.php"  # the pre-jmig original
    assert h["templates/tpl/css/jmig-j4-compat.css"]["op"] == "delete"
    assert not any(k.startswith("templates/other/") for k in h)


def test_copy_takes_over_module_layouts_that_name_the_original(tmp_path):
    """A module with "layout": "<original>:<name>" loads the original's unrepaired override (J4 fatal on
    $item->params) even when the copy is active; it must be pointed at the copy's override."""
    rows = {1: {"id": 1, "module": "mod_menu", "params": json.dumps({"menutype": "mainmenu", "layout": "orig:mainmenu"})},
            2: {"id": 2, "module": "mod_login", "params": json.dumps({"layout": "orig:missing"})}}

    class FakeRemote:
        def query(self, sql, args=None):
            return list(rows.values()) if "#__modules" in sql else []

        def scalar(self, sql, args=None):
            return rows[args[0]]["params"]

        def execute(self, sql, args=None):
            rows[args[1]]["params"] = args[0]

        def exists(self, rel):
            return rel == "templates/copy/html/mod_menu/mainmenu.php"

    class FakeSite:
        name = "mysite-prod"

        def subdir(self, name):
            d = tmp_path / name
            d.mkdir(exist_ok=True)
            return d

    said = []
    f = Fixer(FakeRemote(), FakeSite(), apply=True, log=said.append)
    f._repoint_module_layouts("orig", "copy")
    assert json.loads(rows[1]["params"]) == {"menutype": "mainmenu", "layout": "copy:mainmenu"}
    assert json.loads(rows[2]["params"])["layout"] == "orig:missing"  # copy has no such override: left alone
    assert any("REVIEW" in m and "mod_login" in m for m in said)
    assert f.undo and f.undo[0]["id"] == 1


def test_akeeba_check_survives_akeeba_8_to_9_swap():
    """Baseline taken in #__ak_stats (id 15); Akeeba 9+ then replaces it with #__akeebabackup_backups, ids from 1."""
    from jmig.pipeline import Pipeline

    new_rows = [{"id": 2, "status": "complete", "backupstart": "2026-12-31 18:52:41", "archivename": "b.jpa",
                 "absolute_path": "/srv/b.jpa", "multipart": 1, "total_size": 5e6},
                {"id": 1, "status": "complete", "backupstart": "2026-12-31 18:40:00", "archivename": "old.jpa",
                 "absolute_path": "/srv/old.jpa", "multipart": 1, "total_size": 5e6}]

    class Attr:
        st_size = 5_000_000

    class FakeRemote:
        sftp = type("S", (), {"stat": staticmethod(lambda p: Attr())})()

        def table_exists(self, t):
            return t == "#__akeebabackup_backups"

        def scalar(self, sql, args=None):
            return 2

        def query(self, sql, args=None):
            if "backupstart >=" in sql:
                return [r for r in new_rows if r["backupstart"] >= args[0]][:1]
            return [r for r in new_rows if r["id"] > args[0]][:1]

        def server_to_sftp(self, p):
            return p

    p = Pipeline.__new__(Pipeline)
    p.state = {"steps": {}, "artifacts": {}}
    p.remote = lambda: FakeRemote()
    p.artifact = lambda k, v: p.state["artifacts"].__setitem__(k, v)
    # recorded table differs: go by baseline time, not id
    ok, detail = p._akeeba_check({"after_id": 15, "akeeba_table": "#__ak_stats", "baseline_utc": "2026-12-31 18:48:02"})
    assert ok and "#2" in detail and p.state["artifacts"]["akeeba_archive"] == "/srv/b.jpa"
    # saved by an older jmig (no table recorded): impossible id → falls back to the DB dump's end time
    # (local time; converted to UTC, so use an aware timestamp here to keep the test timezone-independent)
    p.state["steps"]["backup_db"] = {"ended": "2026-12-31T18:48:02+00:00"}
    ok, detail = p._akeeba_check({"after_id": 15})
    assert ok and "#2" in detail
    # same table, nothing newer than the baseline id: still waiting
    ok, _ = p._akeeba_check({"after_id": 2, "akeeba_table": "#__akeebabackup_backups", "baseline_utc": "x"})
    assert not ok


def test_parity_treats_jmig_template_copy_as_its_original(tmp_path):
    from jmig.parity import compare

    def audit(name, styles, exts):
        p = tmp_path / f"{name}.json"
        p.write_text(json.dumps({"facts": {"joomla_version": "4.4.14", "template_styles": styles,
                                           "third_party_extensions": exts}}))
        return p

    orig_ext = {"type": "template", "element": "breeze", "folder": "", "client_id": 0, "enabled": 1, "version": "2.4.1"}
    orig_style = {"template": "breeze", "client_id": 0, "home": "1", "title": "Breeze - Default"}
    dev = audit("dev", [orig_style], [orig_ext])
    prod = audit("prod", [dict(orig_style, home="0"),
                          {"template": "site_prod_updated", "client_id": 0, "home": "1",
                           "title": "Breeze - Default (updated)"}],
                 [orig_ext, dict(orig_ext, element="site_prod_updated")])
    results, _ = compare(dev, prod)
    assert not [m for lvl, m in results if lvl == "BLOCKER"], results
    assert any(lvl == "WARN" and "site_prod_updated" in m for lvl, m in results)
    # both sides on their own copies: no warning either
    dev2 = audit("dev2", [dict(orig_style, home="0"), {"template": "site_dev_updated", "client_id": 0, "home": "1",
                                                      "title": "Breeze - Default (updated)"}],
                 [orig_ext, dict(orig_ext, element="site_dev_updated")])
    results, _ = compare(dev2, prod)
    assert results == [("OK", "No differences in the compared facts")] or not [
        m for lvl, m in results if lvl in ("BLOCKER", "WARN")], results
    # a genuinely different template still blocks
    other = audit("other", [dict(orig_style, template="other")], [dict(orig_ext, element="other")])
    results, _ = compare(other, prod)
    assert any(lvl == "BLOCKER" for lvl, _ in results)


@pytest.mark.parametrize("dev_v,prod_v,level", [("5.4.11", "5.4.12", "WARN"), ("5.4.11", "6.0.0", "BLOCKER"),
                                                ("4.4.14", "5.4.12", "BLOCKER")])
def test_parity_joomla_patch_release_only_warns(tmp_path, dev_v, prod_v, level):
    from jmig.parity import compare
    files = []
    for name, v in (("dev", dev_v), ("prod", prod_v)):
        p = tmp_path / f"{name}.json"
        p.write_text(json.dumps({"facts": {"joomla_version": v}}))
        files.append(p)
    results, _ = compare(*files)
    assert [lvl for lvl, m in results if "Joomla" in m] == [level]


@pytest.mark.parametrize("global_cap,contact_cap,level", [
    ("recaptcha", "", "BLOCKER"),          # J3 plugin gone after the upgrade
    ("powcaptcha", "", "OK"),
    ("0", "recaptcha_invisible", "BLOCKER"),  # component override points at a disabled plugin
    ("0", "", None),
])
def test_audit_flags_captcha_without_plugin(global_cap, contact_cap, level):
    from jmig.audit import Audit

    class FakeRemote:
        def query(self, sql, args=None):
            if "folder = 'captcha'" in sql:
                return [{"element": "powcaptcha", "enabled": 1}, {"element": "recaptcha_invisible", "enabled": 0}]
            return [{"element": "com_contact", "params": json.dumps({"captcha": contact_cap})}]

        def joomla_config(self):
            return {"captcha": global_cap}

    a = Audit.__new__(Audit)
    a.r, a.major, a.findings = FakeRemote(), 6, []
    a.check_captcha()
    assert [f.level for f in a.findings if f.area == "captcha"] == ([level] if level else [])
