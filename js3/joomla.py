"""Run PHP inside the site's own Joomla (administrator application) for one request.

Like jmig's php_probe, but the script boots Joomla first, so js3 can use Joomla's installer and
tables and Akeeba's own engine code instead of writing to the database directly. Input travels
in the POST body (never the URL), the script is token-protected, and it is deleted afterwards.
Its name starts with jmig-probe- so jmig's leftover sweep also removes it if a run is cut off.
"""
from __future__ import annotations

import base64
import json
import posixpath
import secrets
import sys
from pathlib import Path

import requests

from jmig.remote import Remote

BOOT = r"""
@set_time_limit(0);
@ignore_user_abort(true);
@ini_set('display_errors', '0');
ob_start();
$IN = json_decode(file_get_contents('php://input'), true) ?: [];
function js3_out(array $data) {
    if (!defined('JS3_DONE')) define('JS3_DONE', 1);
    while (ob_get_level()) ob_end_clean();
    echo json_encode($data + ['ok' => true], JSON_PARTIAL_OUTPUT_ON_ERROR | JSON_UNESCAPED_SLASHES);
    exit;
}
register_shutdown_function(function () {
    $e = error_get_last();
    if (!defined('JS3_DONE') && $e && in_array($e['type'], [E_ERROR, E_PARSE, E_CORE_ERROR, E_COMPILE_ERROR], true)) {
        while (ob_get_level()) ob_end_clean();
        echo json_encode(['ok' => false, 'error' => 'PHP fatal: ' . $e['message'] . ' (' . $e['file'] . ':' . $e['line'] . ')']);
    }
});
try {
    define('_JEXEC', 1);
    define('JPATH_BASE', __DIR__ . '/administrator');
    require_once JPATH_BASE . '/includes/defines.php';
    require_once JPATH_BASE . '/includes/framework.php';
    $container = \Joomla\CMS\Factory::getContainer();
    $container->alias('session.web', 'session.web.administrator')
        ->alias('session', 'session.web.administrator')
        ->alias('JSession', 'session.web.administrator')
        ->alias(\Joomla\CMS\Session\Session::class, 'session.web.administrator')
        ->alias(\Joomla\Session\Session::class, 'session.web.administrator')
        ->alias(\Joomla\Session\SessionInterface::class, 'session.web.administrator');
    $app = $container->get(\Joomla\CMS\Application\AdministratorApplication::class);
    \Joomla\CMS\Factory::$application = $app;
    $app->createExtensionNamespaceMap();
    $app->loadLanguage();
    $db = $container->get(\Joomla\Database\DatabaseInterface::class);
    $MESSAGES = function () use ($app) {
        return array_map(fn($m) => ($m['type'] ?? '') . ': ' . strip_tags((string) ($m['message'] ?? '')), $app->getMessageQueue(true));
    };
%s
} catch (\Throwable $e) {
    js3_out(['ok' => false, 'error' => get_class($e) . ': ' . $e->getMessage(), 'where' => $e->getFile() . ':' . $e->getLine()]);
}
"""


class PHPError(RuntimeError):
    pass


def run(remote: Remote, body: str, payload: dict | None = None, timeout: int = 120) -> dict:
    """Run `body` (PHP, inside a booted Joomla; $IN holds `payload`; finish with js3_out([...]))."""
    name = f"jmig-probe-js3-{secrets.token_hex(8)}.php"
    token = secrets.token_hex(16)
    php = ("<?php if (!hash_equals('%s', $_SERVER['HTTP_X_JS3_TOKEN'] ?? '')) { http_response_code(404); exit; }\n"
           "header('Content-Type: application/json');\n" % token) + BOOT % body
    remote._deployed = True  # jmig's final cleanup then verifies the web root is clean
    remote.write_bytes(name, php.encode())
    try:
        resp = requests.post(f"{remote.site.url}/{name}", data=json.dumps(payload or {}),
                             headers={"X-JS3-Token": token, "Content-Type": "application/json",
                                      "User-Agent": "js3/1.0"}, timeout=timeout)
        try:
            data = resp.json()
        except ValueError:
            raise PHPError(f"HTTP {resp.status_code} from the js3 probe, not JSON: {resp.text[:400]!r}")
    finally:
        try:
            remote.remove(name)
        except Exception:
            print(f"[warn] could not delete {remote.path(name)}: remove it manually "
                  f"(or run: pipenv run jmig {remote.site.name} cleanup)", file=sys.stderr)
    if not data.get("ok"):
        raise PHPError(f"{data.get('error')}" + (f" at {data['where']}" if data.get("where") else ""))
    return data


# ── PHP syntax check on the server's own PHP ────────────────────────────────
LINT = r"""
    $bad = [];
    foreach ($IN['files'] as $path => $b64) {
        try { token_get_all(base64_decode($b64), TOKEN_PARSE); }
        catch (\ParseError $e) { $bad[$path] = $e->getMessage() . ' (line ' . $e->getLine() . ')'; }
    }
    js3_out(['bad' => $bad, 'php' => PHP_VERSION]);
"""


def lint(remote: Remote, files: dict[str, bytes]) -> tuple[str, dict[str, str]]:
    """(server PHP version, {path: parse error}) for the given PHP sources."""
    res = run(remote, LINT, {"files": {p: base64.b64encode(b).decode() for p, b in files.items()}})
    return res["php"], res["bad"]


# ── Joomla's installer ─────────────────────────────────────────────────────
INSTALL = r"""
    $file = JPATH_ROOT . '/' . $IN['rel'];
    if (!is_file($file)) throw new \RuntimeException('package not found on the server: ' . $IN['rel']);
    \Joomla\CMS\Plugin\PluginHelper::importPlugin('extension');
    \Joomla\CMS\Plugin\PluginHelper::importPlugin('installer');
    $pkg = \Joomla\CMS\Installer\InstallerHelper::unpack($file, true);
    if (!$pkg || empty($pkg['dir'])) throw new \RuntimeException('Joomla could not unpack the package');
    $installer = \Joomla\CMS\Installer\Installer::getInstance();
    $ok = $installer->install($pkg['dir']);
    $manifest = $installer->getManifest();
    \Joomla\CMS\Installer\InstallerHelper::cleanupInstall($file, $pkg['extractdir']);
    js3_out(['installed' => (bool) $ok, 'name' => $manifest ? (string) $manifest->name : '',
             'version' => $manifest ? (string) $manifest->version : '', 'messages' => $MESSAGES()]);
"""


def install_package(remote: Remote, zip_path: Path, log=print, timeout: int = 600) -> dict:
    """Upload a package zip to the site's tmp/ and install it with Joomla's own installer."""
    rel = posixpath.join("tmp", f"js3-{secrets.token_hex(8)}.zip")
    if not remote.isdir("tmp"):
        raise SystemExit("The site has no tmp/ folder in its web root; create it (Joomla needs it for installs).")
    log(f"uploading {zip_path.name} ({zip_path.stat().st_size / 1e6:.1f} MB) to {rel}")
    remote.write_bytes(rel, zip_path.read_bytes())
    try:
        log("installing with Joomla's installer…")
        res = run(remote, INSTALL, {"rel": rel}, timeout=timeout)
    finally:
        if remote.exists(rel):  # Joomla deletes it on success; make sure either way
            try:
                remote.remove(rel)
            except OSError:
                print(f"[warn] could not delete {rel} from the server: remove it manually", file=sys.stderr)
    for m in res.get("messages", []):
        log(f"  Joomla: {m}")
    if not res["installed"]:
        raise PHPError(f"Joomla's installer reported a failure installing {zip_path.name}: "
                       + "; ".join(res.get("messages", [])))
    return res


# ── extension rows through Joomla's Extension table ─────────────────────────
GET_EXT = r"""
    $q = $db->getQuery(true)->select('*')->from('#__extensions')
        ->where($db->quoteName('type') . ' = ' . $db->quote($IN['type']))
        ->where($db->quoteName('element') . ' = ' . $db->quote($IN['element']));
    if (!empty($IN['folder'])) $q->where($db->quoteName('folder') . ' = ' . $db->quote($IN['folder']));
    $row = $db->setQuery($q)->loadAssoc();
    js3_out(['row' => $row ?: null]);
"""

SET_EXT = r"""
    $t = new \Joomla\CMS\Table\Extension($db);
    if (!$t->load((int) $IN['id'])) throw new \RuntimeException('extension ' . $IN['id'] . ' not found');
    $old = ['params' => $t->params, 'enabled' => (int) $t->enabled];
    if (array_key_exists('params', $IN)) $t->params = $IN['params'];
    if (array_key_exists('enabled', $IN)) $t->enabled = (int) $IN['enabled'];
    if (!$t->store()) throw new \RuntimeException('could not save extension ' . $IN['id']);
    \Joomla\CMS\Factory::getCache()->clean('_system');
    js3_out(['old' => $old]);
"""


def get_extension(remote: Remote, type_: str, element: str, folder: str = "") -> dict | None:
    return run(remote, GET_EXT, {"type": type_, "element": element, "folder": folder})["row"]


def set_extension(remote: Remote, ext_id: int, params: str | None = None, enabled: int | None = None) -> dict:
    """Save params and/or enabled through Joomla's Extension table. Returns the old values."""
    payload: dict = {"id": ext_id}
    if params is not None:
        payload["params"] = params
    if enabled is not None:
        payload["enabled"] = enabled
    return run(remote, SET_EXT, payload)["old"]
