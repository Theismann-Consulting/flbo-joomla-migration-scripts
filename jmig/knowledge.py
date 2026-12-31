"""Static knowledge about Joomla versions used by the audit.

Requirements per https://manual.joomla.org/docs/get-started/technical-requirements/
(minimums; recommended in comments). Re-check the manual before each stage.
"""
from __future__ import annotations

# Stage target -> minimum requirements
REQUIREMENTS = {
    "4.4": {"php": (7, 2, 5), "mysql": (5, 6, 0), "mariadb": (10, 1, 0)},   # PHP 8.1+ recommended
    "5.4": {"php": (8, 1, 0), "mysql": (8, 0, 13), "mariadb": (10, 4, 0)},  # PHP 8.3 recommended
    "6":   {"php": (8, 3, 0), "mysql": (8, 0, 13), "mariadb": (10, 4, 0)},  # PHP 8.4 / MySQL 8.4 recommended
}

# Highest PHP each major officially supports (approximate; confirm in the manual).
PHP_MAX_FOR_MAJOR = {3: (8, 0), 4: (8, 3), 5: (8, 4)}


def php_window(current_major: int, next_target: str | None):
    """(min, max) PHP to run while upgrading to next_target.

    The max comes from the version being installed: the old version only has to run
    long enough to perform the update (the site proves whether it does), but the new
    one has to keep running afterwards.
    """
    if not next_target or next_target not in REQUIREMENTS:
        return None
    lo = REQUIREMENTS[next_target]["php"][:2]
    hi = PHP_MAX_FOR_MAJOR.get(int(next_target.split(".")[0]))
    return (lo, hi)


# Required (or strongly recommended) PHP extensions for J4+
PHP_EXTENSIONS_REQUIRED = ["json", "simplexml", "dom", "zlib", "gd", "mbstring", "openssl"]
PHP_EXTENSIONS_ONE_OF = [("mysqli", "pdo_mysql")]
PHP_EXTENSIONS_RECOMMENDED = ["intl", "zip", "curl", "fileinfo", "sodium"]


def upgrade_path(version: str) -> list[str]:
    """The staged path from `version` to the latest major."""
    try:
        major, minor = (int(x) for x in version.split(".")[:2])
    except ValueError:
        return []
    steps: list[str] = []
    if major < 3:
        return ["Joomla < 3 is not supported by this toolkit"]
    if major == 3:
        if minor < 10 or version != "3.10.12":
            steps.append("3.10.12 (latest J3; required for the J4 Pre-Update Check)")
        steps.append("4.4.x (latest)")
        major = 4
    if major == 4:
        if not (steps or version.startswith("4.4")):
            steps.append("4.4.x (latest)")
        steps.append("5.4.x (latest)")
        major = 5
    if major == 5:
        if not (steps or version.startswith("5.4")):
            steps.append("5.4.x (latest)")
        steps.append("6.x (latest)")
    return steps


# PHP calls that a Joomla major removed. A plugin making them crashes every page it runs on (system plugins:
# the whole site and admin, and Joomla Update's own finalising step).
REMOVED_API = {
    4: [(r"->isSite\s*\(", "isSite()"), (r"->isAdmin\s*\(", "isAdmin()"), (r"\bJRequest::", "JRequest"),
        (r"\bJError::", "JError"), (r"->getCfg\s*\(", "getCfg()")],
}
# Calls with an exact replacement that already works on Joomla 3.7+ (so the repair is safe before the upgrade too).
REMOVED_API_REPAIRS = {
    "isSite()": (r"->isSite\s*\(\s*\)", "->isClient('site')"),
    "isAdmin()": (r"->isAdmin\s*\(\s*\)", "->isClient('administrator')"),
}
# A line mentioning one of these is a guarded, version-aware call, not a crash.
REMOVED_API_GUARDS = ("isClient", "method_exists", "version_compare", "JVERSION", "is_callable")


# Core templates
J3_SITE_TEMPLATES = {"protostar", "beez3"}
J3_ADMIN_TEMPLATES = {"isis", "hathor"}
J4_SITE_TEMPLATES = {"cassiopeia"}
J4_ADMIN_TEMPLATES = {"atum"}

# Module positions offered by Cassiopeia (for remapping after template switch)
CASSIOPEIA_POSITIONS = [
    "topbar", "below-top", "menu", "search", "banner", "top-a", "top-b",
    "main-top", "main-bottom", "breadcrumbs", "sidebar-left", "sidebar-right",
    "bottom-a", "bottom-b", "footer", "debug", "error-403", "error-404",
]

# Content plugin tags handled by core
CORE_CONTENT_TAGS = {"loadposition", "loadmodule", "loadmoduleid"}

# Core features that disappear on the way to 6
REMOVED_FEATURES = {
    ("component", "com_search"): "Deprecated in 4, removed from core in 5. Switch menus/modules to Smart Search (com_finder) and index content.",
    ("module", "mod_search"): "Removed from core in 5. Replace with the Smart Search module (mod_finder).",
    ("plugin_folder", "search"): "Search plugins go away with com_search in 5.",
}

# Hints for frequently seen third-party extensions (keyed by element).
# Wording is deliberately cautious: always confirm on the vendor's site.
EXTENSION_HINTS = {
    "com_akeeba": "Akeeba Backup 8 is J3-only. After the J4 step install Akeeba Backup 9+ (com_akeebabackup); it can import the old profiles. Then uninstall com_akeeba.",
    "com_admintools": "Update to the latest J3 release first; the vendor ships separate J4+ packages. Temporarily disable Admin Tools' .htaccess/WAF rules during core upgrades (they often block com_joomlaupdate's extract.php).",
    "com_k2": "K2 has no official J4+ release. Plan to convert K2 items to core articles (or replace K2) BEFORE upgrading.",
    "com_jce": "JCE supports J4/5/6. Update JCE to its latest version before and after each core step.",
    "com_rsform": "RSForm! Pro has J4/J5 versions. Update to the latest J3 build first, then install the J4+ build after the core upgrade.",
    "com_kunena": "Kunena 5.x is J3-only; Kunena 6.x targets J4/5. Follow Kunena's upgrade guide; test carefully.",
    "com_jevents": "JEvents 3.6+ supports J4/J5. Update before and after the core step.",
    "com_comprofiler": "Community Builder 2.7+ supports J4/J5. Update before the core step.",
    "com_sh404sef": "sh404SEF is discontinued (no J4 version). Remove it and use core SEF; record its custom URLs and add redirects.",
    "com_widgetkit": "Check YOOtheme Widgetkit support for your target; older Widgetkit versions break on J4+.",
    "com_phocagallery": "Phoca Gallery 4.x is J3; 5.x supports J4/5. Upgrade it separately after the core step.",
    "com_phocadownload": "Phoca Download 4.x is J3; newer versions support J4/5.",
    "com_sppagebuilder": "SP Page Builder 4+/5 supports J4/J5. Update to the newest version first.",
    "com_gantry5": "Gantry 5 supports J4/J5 (check J6 status). Gantry 4 templates do NOT work on J4+.",
    "com_virtuemart": "VirtueMart 4 supports J4/J5. Upgrade VirtueMart before/after core per their docs.",
    "com_acymailing": "AcyMailing 5 is J3-only. Install AcyMailing 7+ (com_acym) and use its migration tool.",
    "com_acym": "AcyMailing 7+ supports J4/J5. Keep updated.",
    "com_easyblog": "EasyBlog 6 supports J4. Check current J5/J6 status with StackIdeas.",
    "com_osmap": "OSMap 5 supports J4/J5.",
    "com_breezingforms": "BreezingForms (Crosstec) has a J4 version; legacy J3 versions break.",
    "com_chronoforms": "ChronoForms 6 is J3-only; ChronoForms 7/8 targets J4/J5 and needs forms rebuilt.",
    "com_fabrik": "Fabrik 4 supports J4/J5 (major rewrite). Treat as high risk.",
    "com_eventbooking": "Events Booking 4.x supports J4/J5.",
    "com_jdownloads": "jDownloads 4 supports J4/J5.",
    "com_djclassifieds": "Check DJ-Extensions for J4+ builds.",
    "sourcerer": "Regular Labs Sourcerer supports J4/5. J3 builds won't run on J4: reinstall the J4 build after the core step.",
    "modulesanywhere": "Regular Labs Modules Anywhere supports J4/5. Reinstall the J4 build after the core step.",
    "advancedmodules": "Regular Labs Advanced Module Manager supports J4/5. Reinstall the J4 build after the core step.",
    "regularlabs": "Regular Labs library: reinstall the J4 build after the core step.",
    "jw_sig": "Simple Image Gallery has J4 versions; update it.",
    "jw_allvideos": "AllVideos has J4 versions; update it.",
    "shackfeaturedarticles": "Check Joomlashack for J4+ builds.",
    "ostrainingbreeze": "OSTraining Breeze is a J3 template: it will not render on J4+. Plan to switch to Cassiopeia or a J4+ template.",
}

# PHP/Joomla failures, matched against the raw HTML
ERROR_MARKERS = [
    r"Fatal error", r"Parse error", r"Warning</b>:", r"Notice</b>:", r"Deprecated</b>:",
    r"Uncaught (?:Error|Exception)", r"Error displaying the error page",
    r"Call to undefined (?:method|function)", r"Class \S+ not found", r"An error has occurred",
]
# Untranslated language keys, matched against VISIBLE text only (the <head> legitimately
# carries keys for Joomla's JS, e.g. JLIB_FORM_FIELD_INVALID)
UNTRANSLATED_MARKERS = [r"\b(?:JLIB|JGLOBAL|JERROR|COM|MOD|TPL|PLG|LIB)_[A-Z0-9]+_[A-Z0-9_]+\b"]


# Core tables (without prefix): Joomla 3.10's installation SQL, plus tables added in 4.x–6.x.
# Used to tell core tables (Joomla's Database Fix handles them) from third-party ones.
_J3_CORE = """action_log_config action_logs action_logs_extensions action_logs_users assets associations
banner_clients banner_tracks banners categories contact_details content content_frontpage content_rating
content_types contentitem_tag_map core_log_searches extensions fields fields_categories fields_groups
fields_values finder_filters finder_links finder_links_terms0 finder_links_terms1 finder_links_terms2
finder_links_terms3 finder_links_terms4 finder_links_terms5 finder_links_terms6 finder_links_terms7
finder_links_terms8 finder_links_terms9 finder_links_termsa finder_links_termsb finder_links_termsc
finder_links_termsd finder_links_termse finder_links_termsf finder_taxonomy finder_taxonomy_map finder_terms
finder_terms_common finder_tokens finder_tokens_aggregate finder_types languages menu menu_types messages
messages_cfg modules modules_menu newsfeeds overrider postinstall_messages privacy_consents privacy_requests
redirect_links schemas session tags template_styles ucm_base ucm_content ucm_history update_sites
update_sites_extensions updates user_keys user_notes user_profiles user_usergroup_map usergroups users
utf8_conversion viewlevels"""
_J4PLUS_CORE = """finder_links_terms finder_logging history mail_templates workflows workflow_associations
workflow_stages workflow_transitions webauthn_credentials scheduler_tasks scheduler_logs guidedtours
guidedtour_steps user_mfa schemaorg tuf_metadata"""
CORE_TABLES = frozenset((_J3_CORE + " " + _J4PLUS_CORE).split())


# ── Joomla 3 → 4+ code fixes for templates and layout overrides ─────────────────
# (label, regex, replacement or None for report-only, path filter regex or None)
# Replacements are deliberately narrow: each applies only where the meaning is unambiguous.
TEMPLATE_FIXES = [
    ("menu item ->params is protected in J4: use getParams()",
     r"(\$(?:item|active|activeItem|menuItem|menuitem|currentItem|home|default|menuitem_active))->params\b(?!\s*\()",
     r"\1->getParams()", r"/html/mod_menu/"),
    ("menu item ->params is protected in J4: use getParams()",
     r"((?:getActive|getDefault)\(\)|getItem\([^()]*\))->params\b(?!\s*\()", r"\1->getParams()", None),
    ("getCfg() was removed in J4: use get()", r"(\$(?:app|application|mainframe)|getApplication\(\))->getCfg\(",
     r"\1->get(", None),
    ("JRequest was removed in J4: use the application input",
     r"\bJRequest::get(Cmd|Int|Uint|Word|String|Bool|Float|Base64|Alnum)\(",
     r"JFactory::getApplication()->input->get\1(", None),
    ("JRequest was removed in J4: use the application input", r"\bJRequest::getVar\(",
     r"JFactory::getApplication()->input->get(", None),
    ("JHtml behavior.framework/mootools/modal/tooltip were removed in J4",
     r"(J?HTMLHelper|JHtml)::_\(\s*['\"]behavior\.(?:framework|mootools|modal|tooltip)['\"][^;]*\);",
     r"/* jmig: removed for Joomla 4 (no longer exists): \g<0> */", None),
    ("templates/system/css/general.css no longer exists in J4",
     r"(\$\w+->addStyleSheet\([^;]*templates/system/css/general\.css[^;]*\);)",
     r"/* jmig: file removed in Joomla 4: \1 */", None),
    ("JError was removed in J4 (review manually)", r"\bJError::", None, None),
    ("each() was removed in PHP 8 (review manually)", r"(?<![\w>$])each\s*\(", None, None),
    ("create_function() was removed in PHP 8 (review manually)", r"\bcreate_function\s*\(", None, None),
    ("media/jui assets were removed in J4 (review: 404s, no fatal error)", r"media/jui/", None, None),
]


# ── Joomla 4 core markup on a Joomla 3 (Bootstrap 2) template ──────────────────────
# J4's core modules (login, breadcrumbs, …) emit Bootstrap 5 classes and Font Awesome
# `icon-*` classes. A J3 template styles neither: labels that should be hidden show up,
# input groups and checkboxes fall apart, and icons render as stray characters because the
# J3 IcoMoon font (media/jui/fonts) no longer exists. jmig adds this stylesheet to the
# template (loaded after template.css) plus Joomla 4's own icon stylesheet.
COMPAT_CSS_NAME = "jmig-j4-compat.css"
COMPAT_CSS_VERSION = 4
COMPAT_CSS = """/* jmig-j4-compat v{version}: Joomla 4 core-markup support for a Joomla 3 (Bootstrap 2) template.
   Generated by jmig template-compat. Safe to edit; delete it (and its line in index.php) to remove. */

/* Bootstrap 5 utilities used by Joomla 4 core layouts */
.visually-hidden, .visually-hidden-focusable:not(:focus):not(:focus-within) {
  position: absolute !important; width: 1px !important; height: 1px !important; padding: 0 !important;
  margin: -1px !important; overflow: hidden !important; clip: rect(0, 0, 0, 0) !important;
  white-space: nowrap !important; border: 0 !important; }
.w-100 { width: 100% !important; }
.float-start { float: left !important; }
.list-unstyled { padding-left: 0; margin-left: 0; list-style: none; }

/* Icons: the J3 template points icon-* ::before at IcoMoon (deleted in J4); use Joomla's Font Awesome.
   FA 6 name first (Joomla 5/6), FA 5 as fallback (Joomla 4). */
[class^="icon-"]::before, [class*=" icon-"]::before {
  font-family: "Font Awesome 6 Free", "Font Awesome 5 Free" !important; font-weight: 900; font-style: normal; }

/* Form controls */
.form-group { margin-bottom: 10px; }
.input-group { position: relative; display: flex; flex-wrap: nowrap; align-items: stretch; width: 100%; }
.input-group > .form-control { position: relative; flex: 1 1 auto; width: 1%; min-width: 0; margin: 0;
  height: auto; box-sizing: border-box; padding: 6px 8px; }
.input-group > :not(:first-child) { margin-left: -1px; border-top-left-radius: 0; border-bottom-left-radius: 0; }
.input-group > :not(:last-child) { border-top-right-radius: 0; border-bottom-right-radius: 0; }
.input-group-text { display: flex; align-items: center; padding: 4px 10px; color: #555; background: #eee;
  border: 1px solid #ccc; border-radius: 4px; }
.input-group > .btn { display: flex; align-items: center; margin: 0; }
.form-check { display: flex; align-items: center; gap: .4em; margin: 4px 0; }
.form-check-input, .form-check-label { margin: 0 !important; }

/* Buttons: Bootstrap 5 names mapped onto the template's Bootstrap 2 button look */
.btn-secondary { color: #333; background-color: #f5f5f5; border: 1px solid #ccc; }
.btn-secondary:hover, .btn-secondary:focus { color: #333; background-color: #e6e6e6; }
.btn.w-100 { display: block; box-sizing: border-box; text-align: center; }
.plg_system_webauthn_login_button { display: flex !important; align-items: center; justify-content: center;
  gap: .5em; margin-bottom: 8px; }
.plg_system_webauthn_login_button svg { width: 1.4em; height: 1.4em; }

/* Breadcrumbs */
.mod-breadcrumbs { display: flex; flex-wrap: wrap; align-items: center; gap: .4em; }
.mod-breadcrumbs .breadcrumb-item + .breadcrumb-item::before {
  content: url("../../../media/system/images/arrow.png"); padding: 0 .5em 0 .2em; }  /* J3's separator image */
.mod-breadcrumbs__divider { color: #999; }
"""


# ── Module chrome (module "style") for J3 templates on J4+ ────────────────────────────
# J4 only ships html5/none/outline/table chromes and ignores J3 modChrome_* functions, so
# J3 styles fall back to "no wrapper, no title". jmig adds chrome layouts that reproduce
# J3's built-in xhtml, or call the template's own modChrome_<style>() functions.
GENERATED_MARK = "jmig-generated"
CHROME_BRIDGE = """<?php
/* {mark}: Joomla 4+ module chrome for the Joomla 3 "{style}" style.
   It calls the template's own modChrome_{style}() from html/modules.php. Safe to edit or delete. */
defined('_JEXEC') or die;

require_once JPATH_THEMES . '/{template}/html/modules.php';

$module  = $displayData['module'];
$params  = $displayData['params'];
$attribs = $displayData['attribs'];

if ((string) $module->content === '') {{
    return;
}}

modChrome_{style}($module, $params, $attribs);
"""
CHROME_XHTML = """<?php
/* {mark}: Joomla 4+ module chrome reproducing Joomla 3's built-in "xhtml" style
   (<div class="moduletable"> + <h3> title). Safe to edit or delete. */
defined('_JEXEC') or die;

$module  = $displayData['module'];
$params  = $displayData['params'];

if ((string) $module->content === '') {{
    return;
}}

$moduleTag     = $params->get('module_tag', 'div');
$bootstrapSize = (int) $params->get('bootstrap_size', 0);
$moduleClass   = $bootstrapSize !== 0 ? ' span' . $bootstrapSize : '';
$headerTag     = htmlspecialchars($params->get('header_tag', 'h3'), ENT_COMPAT, 'UTF-8');
$headerClass   = htmlspecialchars($params->get('header_class', ''), ENT_COMPAT, 'UTF-8');

echo '<' . $moduleTag . ' class="moduletable' . htmlspecialchars((string) $params->get('moduleclass_sfx'), ENT_COMPAT, 'UTF-8')
    . $moduleClass . '">';
if ($module->showtitle) {{
    echo '<' . $headerTag . ($headerClass !== '' ? ' class="' . $headerClass . '"' : '') . '>' . $module->title
        . '</' . $headerTag . '>';
}}
echo $module->content;
echo '</' . $moduleTag . '>';
"""

# Joomla 3-style login form for Joomla 4+: the markup J3's mod_login produced, which a
# Bootstrap 2 template already styles (input-prepend icons, compact fields, small button).
# No show-password toggle, no extra (passwordless) buttons.
LOGIN_J3_LAYOUT = """<?php
/* {mark}: Joomla 3-style login form for Joomla 4+, so the module looks the way this (Joomla 3)
   template styles it. No show-password toggle and no passwordless-login button. Safe to edit or delete. */
defined('_JEXEC') or die;

use Joomla\\CMS\\Component\\ComponentHelper;
use Joomla\\CMS\\HTML\\HTMLHelper;
use Joomla\\CMS\\Language\\Text;
use Joomla\\CMS\\Plugin\\PluginHelper;
use Joomla\\CMS\\Router\\Route;

$app->getDocument()->getWebAssetManager()->useScript('core')->useScript('keepalive');
$usersConfig = ComponentHelper::getParams('com_users');
?>
<form action="<?php echo Route::_('index.php', true); ?>" method="post" id="login-form" class="form-inline">
    <?php if ($params->get('pretext')) : ?>
        <div class="pretext"><p><?php echo $params->get('pretext'); ?></p></div>
    <?php endif; ?>
    <div class="userdata">
        <div id="form-login-username" class="control-group">
            <div class="controls">
                <div class="input-prepend">
                    <span class="add-on">
                        <span class="icon-user hasTooltip" title="<?php echo Text::_('MOD_LOGIN_VALUE_USERNAME'); ?>"></span>
                        <label for="modlgn-username" class="element-invisible"><?php echo Text::_('MOD_LOGIN_VALUE_USERNAME'); ?></label>
                    </span>
                    <input id="modlgn-username" type="text" name="username" class="input-small" tabindex="0" size="18"
                           autocomplete="username" placeholder="<?php echo Text::_('MOD_LOGIN_VALUE_USERNAME'); ?>">
                </div>
            </div>
        </div>
        <div id="form-login-password" class="control-group">
            <div class="controls">
                <div class="input-prepend">
                    <span class="add-on">
                        <span class="icon-lock hasTooltip" title="<?php echo Text::_('JGLOBAL_PASSWORD'); ?>"></span>
                        <label for="modlgn-passwd" class="element-invisible"><?php echo Text::_('JGLOBAL_PASSWORD'); ?></label>
                    </span>
                    <input id="modlgn-passwd" type="password" name="password" class="input-small" tabindex="0" size="18"
                           autocomplete="current-password" placeholder="<?php echo Text::_('JGLOBAL_PASSWORD'); ?>">
                </div>
            </div>
        </div>
        <?php if (PluginHelper::isEnabled('system', 'remember')) : ?>
            <div id="form-login-remember" class="control-group checkbox">
                <label for="modlgn-remember" class="control-label"><?php echo Text::_('MOD_LOGIN_REMEMBER_ME'); ?></label>
                <input id="modlgn-remember" type="checkbox" name="remember" class="inputbox" value="yes">
            </div>
        <?php endif; ?>
        <div id="form-login-submit" class="control-group">
            <div class="controls">
                <button type="submit" tabindex="0" name="Submit" class="btn btn-primary login-button"><?php echo Text::_('JLOGIN'); ?></button>
            </div>
        </div>
        <ul class="unstyled">
            <?php if ($usersConfig->get('allowUserRegistration')) : ?>
                <li>
                    <a href="<?php echo Route::_('index.php?option=com_users&view=registration'); ?>">
                        <?php echo Text::_('MOD_LOGIN_REGISTER'); ?> <span class="icon-chevron-right" aria-hidden="true"></span></a>
                </li>
            <?php endif; ?>
            <li>
                <a href="<?php echo Route::_('index.php?option=com_users&view=remind'); ?>"><?php echo Text::_('MOD_LOGIN_FORGOT_YOUR_USERNAME'); ?></a>
            </li>
            <li>
                <a href="<?php echo Route::_('index.php?option=com_users&view=reset'); ?>"><?php echo Text::_('MOD_LOGIN_FORGOT_YOUR_PASSWORD'); ?></a>
            </li>
        </ul>
        <input type="hidden" name="option" value="com_users">
        <input type="hidden" name="task" value="user.login">
        <input type="hidden" name="return" value="<?php echo $return; ?>">
        <?php echo HTMLHelper::_('form.token'); ?>
    </div>
    <?php if ($params->get('posttext')) : ?>
        <div class="posttext"><p><?php echo $params->get('posttext'); ?></p></div>
    <?php endif; ?>
</form>
"""
