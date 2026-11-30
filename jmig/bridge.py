"""Temporary HTTP database bridge, for hosts where the DB is only reachable from the web server.

jmig uploads a random-named PHP file over SFTP. It reads the DB credentials from the
site's own configuration.php (they never leave the server) and runs the queries jmig
sends. Protection:

* 256-bit token sent in a header; only its SHA-256 hash is stored in the file
* locked to the client address the server sees (learned at deploy; JMIG_BRIDGE_IP_LOCK=0 to disable)
* HTTPS only (localhost excepted, for the test rig)
* POST only; anything else gets a bare 404
* read-only unless jmig deploys it in write mode: SELECT/SHOW/DESCRIBE/EXPLAIN only, no INTO OUTFILE/DUMPFILE or
  LOAD_FILE, and every request runs inside START TRANSACTION READ ONLY, so the database itself refuses writes
* write mode lasts only while jmig is writing (back to read-only after each fix / pipeline step / idle minute)
* expires after JMIG_BRIDGE_TTL seconds (default 600): refuses everything, deletes itself
* it stays for the whole command (jmig renews it before it expires) and is removed once, when
  the command ends: normal finish, error, Ctrl-C, terminal close or `kill`
* the expiry is only a safety net for hard crashes (`kill -9`, power loss); every jmig connection
  also sweeps leftovers, and every command verifies at the end that the web root is clean
"""
from __future__ import annotations

import base64
import hashlib
import secrets
import sys
import time
from typing import Iterator, Optional

import pymysql
import requests
from urllib.parse import urlparse

PREFIXES = ("jmig-bridge-", "jmig-probe-")
CONN_ERRNOS = {2002, 2003, 2005, 2006, 2013}

PHP = r"""<?php
// jmig temporary database bridge: created and removed by jmig, expires by itself.
$H = '%(hash)s'; $EXP = %(exp)d; $W = %(write)s; $IP = '%(ip)s';
if (time() > $EXP) { @unlink(__FILE__); http_response_code(404); exit; }
if (($_SERVER['REQUEST_METHOD'] ?? '') !== 'POST'
    || !hash_equals($H, hash('sha256', $_SERVER['HTTP_X_JMIG_TOKEN'] ?? ''))
    || ($IP !== '' && ($_SERVER['REMOTE_ADDR'] ?? '') !== $IP)) { http_response_code(404); exit; }
header('Content-Type: application/json'); header('Cache-Control: no-store'); header('X-Robots-Tag: noindex');
@set_time_limit(300);
function jmig_out($a) { echo json_encode($a, JSON_INVALID_UTF8_SUBSTITUTE | JSON_PARTIAL_OUTPUT_ON_ERROR); exit; }
function jmig_enc($v) { return (is_string($v) && preg_match('//u', $v) !== 1) ? ['__b64' => base64_encode($v)] : $v; }
$req = json_decode(file_get_contents('php://input'), true) ?: [];
if (($req['op'] ?? '') === 'ping') { jmig_out(['ok' => true, 'php' => PHP_VERSION, 'write' => $W, 'ip' => $_SERVER['REMOTE_ADDR'] ?? '']); }
require __DIR__ . '/configuration.php';
$c = new JConfig();
$host = $c->host; $port = 3306;
if (preg_match('/^(.+):(\d+)$/', $host, $m)) { $host = $m[1]; $port = (int) $m[2]; }
mysqli_report(MYSQLI_REPORT_ERROR | MYSQLI_REPORT_STRICT);
try {
    $db = mysqli_init();
    $db->options(MYSQLI_OPT_INT_AND_FLOAT_NATIVE, 1);
    $db->real_connect($host, $c->user, $c->password, $c->db, $port);
    $db->set_charset('utf8mb4');
    if (!$W) { $db->query('START TRANSACTION READ ONLY'); }  // the database itself refuses writes
    $results = [];
    foreach (($req['ops'] ?? []) as $op) {
        $sql = $op['sql']; $args = $op['args'] ?? [];
        if (!$W && (!preg_match('/^\s*(SELECT|SHOW|DESCRIBE|EXPLAIN)\b/i', $sql)
                    || preg_match('/\bINTO\s+(OUTFILE|DUMPFILE)\b|\bLOAD_FILE\s*\(/i', $sql))) {
            jmig_out(['ok' => false, 'errno' => -1, 'error' => 'bridge is read-only']);
        }
        if ($args) {
            $st = $db->prepare($sql);
            $st->bind_param(str_repeat('s', count($args)), ...$args);
            $st->execute();
            $r = $st->get_result();
            $affected = $st->affected_rows; $insert = $st->insert_id;
        } else {
            $r = $db->query($sql);
            $affected = $db->affected_rows; $insert = $db->insert_id;
        }
        if ($r instanceof mysqli_result) {
            $cols = array_map(function ($f) { return $f->name; }, $r->fetch_fields());
            $rows = [];
            while ($row = $r->fetch_row()) { $rows[] = array_map('jmig_enc', $row); }
            $results[] = ['cols' => $cols, 'rows' => $rows];
        } else {
            $results[] = ['affected' => $affected, 'insert_id' => $insert];
        }
    }
    if (!$W) { $db->query('ROLLBACK'); }
    jmig_out(['ok' => true, 'results' => $results]);
} catch (mysqli_sql_exception $e) {
    jmig_out(['ok' => false, 'errno' => $e->getCode(), 'error' => $e->getMessage()]);
}
"""


def _to_qmark(sql: str, args) -> str:
    """pymysql-style %s placeholders → mysqli ? placeholders."""
    if args is None:
        return sql
    return sql.replace("%s", "?").replace("%%", "%")


def _dec(v):
    if isinstance(v, dict) and "__b64" in v:
        return base64.b64decode(v["__b64"])
    return v


class Bridge:
    def __init__(self, remote, write: bool = False):
        self.r = remote
        self.write = write
        self.name: Optional[str] = None
        self.token: Optional[str] = None
        self.ttl = int(remote.site.get("JMIG_BRIDGE_TTL", "600"))
        self.deployed_at = 0.0
        self.session = requests.Session()
        self.session.headers["User-Agent"] = "jmig-bridge/1.0"

    @property
    def url(self) -> str:
        return f"{self.r.site.url}/{self.name}"

    def sweep(self, keep: Optional[str] = None) -> int:
        """Delete jmig bridge/probe files left in the web root by earlier (crashed) runs."""
        n = 0
        for a in self.r.listdir(""):
            if a.filename.startswith(PREFIXES) and a.filename.endswith(".php") and a.filename != keep:
                try:
                    self.r.remove(a.filename)
                    n += 1
                except OSError:
                    pass
        if n:
            print(f"[db] removed {n} leftover jmig file(s) from earlier runs", file=sys.stderr)
        return n

    def _php(self, ip: str) -> bytes:
        return (PHP % {"hash": hashlib.sha256(self.token.encode()).hexdigest(), "exp": int(self.deployed_at) + self.ttl,
                       "write": "true" if self.write else "false", "ip": ip.replace("'", "")}).encode()

    def deploy(self) -> None:
        u = urlparse(self.r.site.url)
        if u.scheme != "https" and u.hostname not in ("localhost", "127.0.0.1", "::1"):
            raise SystemExit(f"refusing to use the DB bridge over {u.scheme}:// ({self.r.site.url}): the token and data "
                             "would cross the network unencrypted. Use the site's https:// URL in JMIG_SITE_URL.")
        for attempt in range(3):  # shared hosts drop SFTP connections: confirm the file landed, else reconnect + retry
            try:
                self.remove(quiet=True)
                self.sweep()
                self.token = secrets.token_urlsafe(32)
                self.name = f"jmig-bridge-{secrets.token_hex(12)}.php"
                self.r._deployed = True
                self.deployed_at = time.time()
                # 1) unlocked, token-only: learn the address the server sees us coming from
                self.r.write_bytes(self.name, self._php(""))
                if not self.r.exists(self.name):
                    raise OSError("bridge file did not land on the server")
                ip = self._post({"op": "ping"}, redeploy=False).get("ip", "")
                break
            except (OSError, EOFError, requests.ConnectionError, Exception) as exc:
                if isinstance(exc, SystemExit) or attempt == 2:
                    raise
                print(f"[db] bridge deploy hiccup ({type(exc).__name__}: {str(exc)[:80]}); reconnecting, retrying",
                      file=sys.stderr)
                self.name = None
                self.r.reconnect_sftp()
                time.sleep(3 * (attempt + 1))
        # 2) lock the bridge to that address, then prove the lock lets us in
        self.lock_ip = self.r.site.get("JMIG_BRIDGE_IP_LOCK", "1") not in ("0", "false", "no") and bool(ip)
        if self.lock_ip:
            self.r.write_bytes(self.name, self._php(ip))
        try:
            resp = self._post({"op": "ping"}, redeploy=False)
        except requests.ConnectionError as exc:
            self.remove(quiet=True)
            raise SystemExit(f"the DB bridge locked to {ip} refused us ({exc}). The server sees changing client addresses "
                             "(e.g. a proxy or load balancer); set JMIG_BRIDGE_IP_LOCK=0 to rely on the token alone.")
        self.ip = ip
        renewal = getattr(self, "_announced", False)
        self._announced = True
        if renewal:
            return
        print(f"[db] HTTP bridge deployed ({'read-write' if self.write else 'read-only'}, PHP {resp.get('php')}, "
              f"{'locked to ' + self.ip if self.lock_ip else 'not IP-locked'}, "
              f"expires in {f'{self.ttl // 60} min' if self.ttl >= 60 else f'{self.ttl}s'})", file=sys.stderr)

    def remove(self, quiet: bool = False) -> None:
        if not self.name:
            return
        name, self.name = self.name, None
        for attempt in range(3):
            try:
                self.r.remove(name)
                if not quiet:
                    print("[db] HTTP bridge removed", file=sys.stderr)
                return
            except FileNotFoundError:
                return  # already gone (expired and self-deleted)
            except OSError:
                time.sleep(2)
        print(f"[warn] could not delete {self.r.path(name)} yet; final cleanup will retry", file=sys.stderr)

    def _post(self, payload: dict, redeploy: bool = True) -> dict:
        if not self.name:
            self.deploy()
        elif redeploy and time.time() > self.deployed_at + self.ttl - 60:
            self.deploy()  # renew before the safety-net expiry: replaces the file with a fresh one
        try:
            resp = self.session.post(self.url, json=payload, headers={"X-JMIG-Token": self.token}, timeout=300)
        except requests.ConnectionError:
            # the server closes idle keep-alive connections: retry once on a fresh connection
            self.session.close()
            self.session = requests.Session()
            self.session.headers["User-Agent"] = "jmig-bridge/1.0"
            resp = self.session.post(self.url, json=payload, headers={"X-JMIG-Token": self.token}, timeout=300)
        if resp.status_code == 404 and redeploy:
            # expired or removed (e.g. by another jmig run's sweep): self-heal once
            print("[db] bridge gone (expired or removed); redeploying", file=sys.stderr)
            self.name = None
            self.deploy()
            resp = self.session.post(self.url, json=payload, headers={"X-JMIG-Token": self.token}, timeout=300)
        if resp.status_code != 200:
            raise requests.ConnectionError(f"bridge HTTP {resp.status_code}: {resp.text[:200]}")
        try:
            data = resp.json()
        except ValueError:
            raise requests.ConnectionError(f"bridge returned non-JSON (WAF or PHP error?): {resp.text[:200]}")
        if not data.get("ok"):
            errno, msg = data.get("errno", 0), data.get("error", "?")
            if errno in CONN_ERRNOS:
                raise pymysql.err.OperationalError(errno, msg)
            if errno == -1:
                raise PermissionError(msg)
            raise pymysql.err.ProgrammingError(errno, msg)
        return data

    def raw(self, sql: str, args=None) -> dict:
        if args and sql.lstrip()[:4].upper() == "SHOW":
            # MySQL/MariaDB don't accept placeholders in SHOW: inline escaped literals instead
            from pymysql.converters import escape_item
            sql, args = sql % tuple(escape_item(a, "utf8mb4") for a in args), None
        ops = [{"sql": _to_qmark(sql, args), "args": [None if a is None else str(a) for a in (args or [])]}]
        return self._post({"ops": ops})["results"][0]

    def query(self, sql: str, args=None) -> list[dict]:
        res = self.raw(sql, args)
        cols = res.get("cols", [])
        return [dict(zip(cols, (_dec(v) for v in row))) for row in res.get("rows", [])]

    def execute(self, sql: str, args=None) -> int:
        return int(self.raw(sql, args).get("affected", 0))

    def iter_rows(self, table: str, batch: int = 500) -> Iterator[tuple[list[str], list[tuple]]]:
        """(columns, rows) chunks of a whole table, ordered by primary key when there is one."""
        keys = self.query(f"SHOW KEYS FROM `{table}` WHERE Key_name = 'PRIMARY'")
        order = ", ".join(f"`{k['Column_name']}`" for k in sorted(keys, key=lambda k: int(k["Seq_in_index"])))
        offset = 0
        while True:
            res = self.raw(f"SELECT * FROM `{table}`" + (f" ORDER BY {order}" if order else "")
                           + f" LIMIT {batch} OFFSET {offset}")
            rows = [tuple(_dec(v) for v in row) for row in res.get("rows", [])]
            yield res.get("cols", []), rows
            if len(rows) < batch:
                return
            offset += batch
