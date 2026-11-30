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


@pytest.mark.parametrize("version,stage", [("3.10.12", "4.4"), ("4.2.0", "4.4"), ("4.4.14", "5.4"),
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
