"""SFTP + MySQL access to a Joomla site.

Settings come from sites/<site>.env (see config.py). A blank SFTP password
is prompted for. DB credentials are read from the remote configuration.php
(in memory only) unless JMIG_DB_* overrides are set.
"""
from __future__ import annotations

import getpass
import posixpath
import re
import stat
import sys
import time
from typing import Iterator, Optional

import paramiko
import pymysql
import pymysql.cursors

from .config import ROOT, Site

KNOWN_HOSTS = ROOT / ".jmig_known_hosts"

_CFG_RE = re.compile(
    r"public\s+\$(\w+)\s*=\s*'((?:[^'\\]|\\.)*)'\s*;"
    r"|public\s+\$(\w+)\s*=\s*\"((?:[^\"\\]|\\.)*)\"\s*;"
    r"|public\s+\$(\w+)\s*=\s*([^;'\"]+?)\s*;"
)
SECRET_KEYS = {"password", "secret", "smtppass", "db", "user", "smtpuser", "host",
               "proxy_pass", "proxy_user", "redis_server_auth", "memcached_server_host"}


def parse_joomla_config(raw: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for m in _CFG_RE.finditer(raw):
        key = m.group(1) or m.group(3) or m.group(5)
        if m.group(2) is not None:
            val = m.group(2).replace("\\'", "'").replace("\\\\", "\\")
        elif m.group(4) is not None:
            val = m.group(4)
        else:
            val = (m.group(6) or "").strip()
        out[key] = val
    return out


class ConnectError(SystemExit):
    """SFTP/SSH connection failure (possibly transient). A SystemExit so the CLI prints it cleanly."""


class _AskPolicy(paramiko.MissingHostKeyPolicy):
    """Ask before trusting an unknown SFTP host key, then remember it."""

    def missing_host_key(self, client, hostname, key):
        fp = key.fingerprint if hasattr(key, "fingerprint") else key.get_base64()[:32]
        print(f"\nUnknown host key for {hostname}: {key.get_name()} {fp}")
        if input("Trust this host and remember it? [y/N] ").strip().lower() != "y":
            raise SystemExit("Host key not trusted; aborting.")
        client.get_host_keys().add(hostname, key.get_name(), key)
        client.save_host_keys(str(KNOWN_HOSTS))


class Remote:
    def __init__(self, site: Site):
        self.site = site
        self._ssh: Optional[paramiko.SSHClient] = None
        self._sftp: Optional[paramiko.SFTPClient] = None
        self._db = None
        self._cfg: Optional[dict[str, str]] = None
        self._tunnel = None
        self._bridge = None
        self._last_write = 0.0
        self._deployed = False  # did this session put a jmig file on the server?
        import atexit
        atexit.register(self.close)  # last resort if a caller forgets; close() is idempotent

    # ── lifecycle ──────────────────────────────────────────────────────────
    def __enter__(self) -> "Remote":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def close(self) -> None:
        """Tear everything down in order: DB connection, SSH tunnel, SFTP, SSH.
        Runs on normal exit, on errors and on Ctrl-C (Remote is a context manager)."""
        if self._db is not None:
            try:
                self._db.close()
            except Exception:
                pass
            self._db = None
        self.release_bridge()
        if self._sftp is not None:
            self._final_cleanup()
        if self._tunnel is not None:
            port = self._tunnel.local_port
            self._tunnel.close()
            self._tunnel = None
            print(f"[db] SSH tunnel on 127.0.0.1:{port} closed", file=sys.stderr)
        if self._sftp is not None:
            try:
                self._sftp.close()
            except Exception:
                pass
            self._sftp = None
        if self._ssh is not None:
            self._ssh.close()
            self._ssh = None

    # ── SFTP ───────────────────────────────────────────────────────────────
    @property
    def sftp(self) -> paramiko.SFTPClient:
        if self._sftp is None:
            host = self.site.sftp_host or input("SFTP host: ").strip()
            user = self.site.sftp_user or input("SFTP user: ").strip()
            pw = self.site.get("JMIG_SFTP_PASSWORD") or getpass.getpass(
                f"SFTP password for {user}@{host} (not stored): ")
            ssh = paramiko.SSHClient()
            ssh.load_system_host_keys()
            if KNOWN_HOSTS.exists():
                ssh.load_host_keys(str(KNOWN_HOSTS))
            ssh.set_missing_host_key_policy(_AskPolicy())
            try:
                ssh.connect(host, port=self.site.sftp_port, username=user, password=pw,
                            allow_agent=False, look_for_keys=False, timeout=30)
            except paramiko.BadHostKeyException:
                raise SystemExit(
                    f"SFTP host key for {host} has CHANGED since it was last trusted. This could be a "
                    f"server rebuild or an interception attempt. Verify with your host before removing "
                    f"the old entry from {KNOWN_HOSTS} (or ~/.ssh/known_hosts).")
            except paramiko.AuthenticationException:
                raise SystemExit(f"SFTP login failed for {user}@{host}: check JMIG_SFTP_USER / JMIG_SFTP_PASSWORD "
                                 f"in sites/{self.site.name}.env")
            except (OSError, paramiko.SSHException) as exc:
                # SystemExit, so file helpers that tolerate missing paths (OSError) don't swallow it
                raise ConnectError(f"Cannot connect to SFTP {host}:{self.site.sftp_port}: {exc}")
            self._ssh = ssh
            self._sftp = ssh.open_sftp()
            self._startup_sweep()
        return self._sftp

    # ── jmig's temporary server files (bridge / probe) ────────────────────
    @property
    def _pending_marker(self):
        return self.site.report_dir / ".pending-cleanup"

    def cleanup_server_files(self, keep: Optional[str] = None) -> tuple[list[str], list[str]]:
        """Delete every jmig-bridge-*/jmig-probe-* file in the web root. Returns (removed, remaining)."""
        from .bridge import PREFIXES
        removed, remaining = [], []
        for a in self.listdir(""):
            name = a.filename
            if not (name.startswith(PREFIXES) and name.endswith(".php")) or name == keep:
                continue
            for attempt in range(3):
                try:
                    self.remove(name)
                    removed.append(name)
                    break
                except OSError:
                    import time
                    time.sleep(2)
            else:
                remaining.append(name)
        return removed, remaining

    def _startup_sweep(self) -> None:
        removed, remaining = self.cleanup_server_files()
        marker = self._pending_marker
        if removed:
            print(f"[jmig] removed {len(removed)} leftover jmig file(s) from an earlier run: {', '.join(removed)}",
                  file=sys.stderr)
        if not remaining and marker.exists():
            marker.unlink()
            print("[jmig] pending cleanup from an earlier run is done", file=sys.stderr)

    def _final_cleanup(self) -> None:
        """Verify the web root holds no jmig files; record a pending cleanup if it can't be verified."""
        try:
            removed, remaining = self.cleanup_server_files()
        except Exception as exc:
            removed, remaining = [], [f"(could not list: {exc})"]
        marker = self._pending_marker
        if remaining:
            marker.write_text("\n".join(remaining) + "\n")
            print(f"[warn] could not confirm jmig files are gone ({', '.join(remaining)}). They are inert after "
                  f"their expiry, and the next jmig command for {self.site.name} removes them "
                  f"(or run: pipenv run jmig {self.site.name} cleanup).", file=sys.stderr)
            return
        if marker.exists():
            marker.unlink()
        if self._deployed or removed:
            print("[jmig] verified: no jmig files left on the server", file=sys.stderr)

    def reconnect_sftp(self) -> None:
        """Drop a broken SFTP/SSH connection (the next file operation reconnects). Keeps DB/bridge state."""
        for obj in (self._sftp, self._ssh):
            try:
                if obj is not None:
                    obj.close()
            except Exception:
                pass
        self._sftp = self._ssh = None

    def release_bridge(self) -> None:
        """Remove the DB bridge now; it's redeployed on the next query if needed."""
        if self._bridge is not None:
            try:
                self._bridge.remove()
            except Exception as exc:
                print(f"[warn] bridge removal failed ({exc}); final cleanup will retry", file=sys.stderr)
            self._bridge = None

    def path(self, rel: str = "") -> str:
        if rel.startswith("/"):
            return rel
        return posixpath.normpath(posixpath.join(self.site.web_root, rel)) if rel else self.site.web_root

    # ── server path ↔ SFTP path ────────────────────────────────────────────
    _server_root: Optional[str] = None
    server_root_source: str = ""

    def _root_from(self, abs_dir: str) -> Optional[str]:
        """Prefix such that prefix + web_root == abs_dir (when abs_dir is the Joomla root)."""
        wr = self.site.web_root.rstrip("/")
        if wr and abs_dir.rstrip("/").endswith(wr):
            return abs_dir.rstrip("/")[: -len(wr)]
        return None

    @property
    def server_root(self) -> str:
        """Absolute filesystem prefix that SFTP "/" maps to.

        Order: (1) derived from configuration.php tmp/log paths when they sit inside the
        web root and exist over SFTP; (2) JMIG_SERVER_ROOT; (3) "" (unknown/identity).
        Use detect_server_root() for an authoritative answer from PHP itself.
        """
        if self._server_root is None:
            self._server_root, self.server_root_source = "", "unknown"
            try:
                cfg = self.joomla_config()
            except SystemExit:
                cfg = {}
            for key, suffix in (("tmp_path", "/tmp"), ("log_path", "/administrator/logs")):
                val = (cfg.get(key) or "").rstrip("/")
                if val.endswith(suffix):
                    root = self._root_from(val[: -len(suffix)])
                    if root is not None and self.isdir(suffix.lstrip("/")):
                        self._server_root, self.server_root_source = root, f"derived from {key}"
                        break
            else:
                explicit = self.site.server_root
                if explicit and explicit != "/":
                    self._server_root, self.server_root_source = explicit, "JMIG_SERVER_ROOT"
        return self._server_root

    def detect_server_root(self) -> str:
        """Ask PHP for the real absolute path of the Joomla root (authoritative)."""
        info = self.php_probe("echo json_encode(['dir' => __DIR__]);")
        root = self._root_from(info["dir"])
        if root is None:
            raise SystemExit(f"PHP reports the site lives at {info['dir']}, which doesn't end with "
                             f"JMIG_WEB_ROOT={self.site.web_root}. Fix JMIG_WEB_ROOT.")
        self._server_root, self.server_root_source = root, "detected by PHP probe"
        return root

    def server_to_sftp(self, abs_path: str) -> str:
        """Translate an absolute server path (as in configuration.php) to an SFTP path."""
        sr = self.server_root
        if sr and abs_path.startswith(sr + "/"):
            return abs_path[len(sr):] or "/"
        return abs_path

    def php_probe(self, body: str, timeout: int = 60) -> dict:
        """Upload a one-time, token-protected PHP script to the web root, run it over HTTPS,
        delete it, and return its JSON output. `body` must echo JSON."""
        import secrets
        import requests
        name = f"jmig-probe-{secrets.token_hex(8)}.php"
        token = secrets.token_hex(16)
        php = ("<?php if (!hash_equals('%s', $_GET['t'] ?? '')) { http_response_code(404); exit; }\n"
               "header('Content-Type: application/json');\n%s\n") % (token, body)
        self._deployed = True
        self.write_bytes(name, php.encode())
        try:
            resp = requests.get(f"{self.site.url}/{name}", params={"t": token}, timeout=timeout)
            resp.raise_for_status()
            return resp.json()
        finally:
            try:
                self.remove(name)
            except Exception:
                print(f"[warn] could not delete {self.path(name)}: remove it manually!", file=sys.stderr)

    def stat(self, rel: str):
        try:
            return self.sftp.stat(self.path(rel))
        except (IOError, OSError):
            return None

    def exists(self, rel: str) -> bool:
        return self.stat(rel) is not None

    def isdir(self, rel: str) -> bool:
        st = self.stat(rel)
        return bool(st and stat.S_ISDIR(st.st_mode))

    def listdir(self, rel: str = "") -> list[paramiko.SFTPAttributes]:
        try:
            return self.sftp.listdir_attr(self.path(rel))
        except (IOError, OSError):
            return []

    def read_bytes(self, rel: str) -> Optional[bytes]:
        try:
            with self.sftp.open(self.path(rel), "rb") as fh:
                return fh.read()
        except (IOError, OSError):
            return None

    def read_text(self, rel: str) -> Optional[str]:
        data = self.read_bytes(rel)
        return None if data is None else data.decode("utf-8", errors="replace")

    def makedirs(self, rel_dir: str) -> list[str]:
        """mkdir -p over SFTP. Returns the directories it created (deepest last)."""
        created, parts, cur = [], [p for p in rel_dir.strip("/").split("/") if p], ""
        for part in parts:
            cur = f"{cur}/{part}" if cur else part
            if not self.isdir(cur):
                self.sftp.mkdir(self.path(cur))
                created.append(cur)
        return created

    def write_bytes(self, rel: str, data: bytes) -> None:
        parent = posixpath.dirname(rel)
        if parent and not self.isdir(parent):
            self.makedirs(parent)
        with self.sftp.open(self.path(rel), "wb") as fh:
            fh.write(data)
        if rel.endswith("configuration.php"):
            self.invalidate_config()

    def invalidate_config(self) -> None:
        """Forget cached configuration.php values (after jmig or Joomla rewrites it)."""
        self._cfg = None
        self._server_root = None

    def remove(self, rel: str) -> None:
        self.sftp.remove(self.path(rel))

    def walk(self, rel: str, maxdepth: int = 20, max_entries: int = 200_000) -> Iterator[tuple[str, paramiko.SFTPAttributes]]:
        """Yield (relative path, attrs) for files and dirs below rel."""
        count = 0
        # Absolute paths stay absolute; relative ones are relative to web_root.
        start = "/" if rel == "/" else rel.rstrip("/")
        stack = [(start, 0)]
        while stack:
            cur, depth = stack.pop()
            for a in self.listdir(cur):
                child = posixpath.join(cur, a.filename) if cur else a.filename
                count += 1
                if count > max_entries:
                    return
                yield child, a
                if stat.S_ISDIR(a.st_mode or 0) and depth < maxdepth:
                    stack.append((child, depth + 1))

    def du(self, rel: str) -> tuple[int, int]:
        """(total bytes, file count) under rel."""
        total = files = 0
        for _, a in self.walk(rel):
            if not stat.S_ISDIR(a.st_mode or 0):
                total += a.st_size or 0
                files += 1
        return total, files

    # ── Joomla specifics ─────────────────────────────────────────────────
    def joomla_config(self) -> dict[str, str]:
        if self._cfg is None:
            raw = self.read_text("configuration.php")
            if raw is None:
                raise SystemExit(f"configuration.php not found under {self.site.web_root} "
                                 "(check sftp.web_root, or run `locate`).")
            self._cfg = parse_joomla_config(raw)
        return self._cfg

    def joomla_version(self) -> Optional[str]:
        src = self.read_text("libraries/src/Version.php")
        if src:
            parts = []
            for k in ("MAJOR_VERSION", "MINOR_VERSION", "PATCH_VERSION"):
                m = re.search(rf"const\s+{k}\s*=\s*(\d+)", src)
                parts.append(m.group(1) if m else None)
            if all(parts):
                return ".".join(parts)
        legacy = self.read_text("libraries/cms/version/version.php")
        if legacy:
            r = re.search(r"\$RELEASE\s*=\s*'([\d.]+)'", legacy)
            d = re.search(r"\$DEV_LEVEL\s*=\s*'(\d+)'", legacy)
            if r and d:
                return f"{r.group(1)}.{d.group(1)}"
        xml = self.read_text("administrator/manifests/files/joomla.xml")
        if xml:
            m = re.search(r"<version>([^<]+)</version>", xml)
            if m:
                return m.group(1).strip()
        return None

    # ── Database ───────────────────────────────────────────────────────────
    @property
    def prefix(self) -> str:
        self.check_db_settings()
        return self.site.get("JMIG_DB_PREFIX") or self.joomla_config().get("dbprefix", "jos_")

    def check_db_settings(self) -> None:
        """Stop if the site file names a different database or table prefix than the site itself uses.

        Otherwise jmig would back up, audit and fix the wrong tables (or none) without noticing.
        With JMIG_DB_VIA=http the bridge always connects with configuration.php, so a mismatch is always wrong.
        """
        if getattr(self, "_db_settings_ok", False):
            return
        cfg = self.joomla_config()
        wrong = []
        for key, ck in (("JMIG_DB_NAME", "db"), ("JMIG_DB_PREFIX", "dbprefix")):
            mine, theirs = self.site.get(key), cfg.get(ck)
            if mine and theirs and mine != theirs:
                wrong.append(f"{key} (site file: {mine}, configuration.php: {theirs})")
        if wrong:
            raise SystemExit(f"sites/{self.site.name}.env doesn't match the site's own database settings: "
                             f"{'; '.join(wrong)}. Fix or remove them (jmig reads configuration.php when they're unset).")
        self._db_settings_ok = True

    @property
    def db(self):
        if self._db is None:
            cfg = self.joomla_config()
            g = self.site.get
            host = g("JMIG_DB_HOST") or cfg.get("host", "localhost")
            port = 3306
            if ":" in host:
                host, p = host.rsplit(":", 1)
                port = int(p) if p.isdigit() else 3306
            port = int(g("JMIG_DB_PORT") or port)
            mode = self.db_via
            if mode == "http":
                raise RuntimeError("Remote.db isn't available with JMIG_DB_VIA=http; use query()/execute()")
            if mode == "ssh":
                # Forward over the SFTP connection's SSH transport; the server resolves `host`.
                from .tunnel import Tunnel
                _ = self.sftp  # make sure SSH is connected
                self._tunnel = Tunnel(self._ssh.get_transport(), host, port).start()
                print(f"[db] SSH tunnel 127.0.0.1:{self._tunnel.local_port} → {host}:{port} via SFTP host",
                      file=sys.stderr)
                host, port = "127.0.0.1", self._tunnel.local_port
            elif mode != "direct":
                raise SystemExit(f"JMIG_DB_VIA={mode!r}: use direct, ssh or http")
            self._db = pymysql.connect(
                host=host,
                port=port,
                user=g("JMIG_DB_USER") or cfg.get("user"),
                password=g("JMIG_DB_PASSWORD") or cfg.get("password", ""),
                database=g("JMIG_DB_NAME") or cfg.get("db"),
                charset="utf8mb4",
                cursorclass=pymysql.cursors.DictCursor,
                connect_timeout=20,
                autocommit=False,
            )
        return self._db

    @property
    def db_via(self) -> str:
        """How to reach MySQL: direct | ssh (port forward) | http (temporary PHP bridge)."""
        return self.site.get("JMIG_DB_VIA", "direct").lower()

    def bridge(self, write: bool = False):
        from .bridge import Bridge
        if self._bridge is None or (write and not self._bridge.write):
            if self._bridge is not None:
                self._bridge.remove(quiet=True)
            self._bridge = Bridge(self, write=write)
            self._bridge.deploy()
        return self._bridge

    def _sql(self, sql: str) -> str:
        return sql.replace("#__", self.prefix)

    WRITE_IDLE = 60  # seconds without writes before a read swaps the bridge back to read-only

    def end_writes(self) -> None:
        """Done writing: replace a read-write bridge with a read-only one (lazily, at the next read)."""
        if self._bridge is not None and self._bridge.write:
            self._bridge.remove(quiet=True)
            self._bridge = None
            print("[db] bridge back to read-only", file=sys.stderr)

    def query(self, sql: str, args=None) -> list[dict]:
        if self.db_via == "http":
            if self._bridge is not None and self._bridge.write and time.time() - self._last_write > self.WRITE_IDLE:
                self.end_writes()
            return self.bridge(write=bool(self._bridge and self._bridge.write)).query(self._sql(sql), args)
        with self.db.cursor() as cur:
            cur.execute(self._sql(sql), args)
            return list(cur.fetchall())

    def iter_rows(self, table: str, batch: int = 500):
        """Yield (columns, [row tuples]) chunks of a whole table."""
        if self.db_via == "http":
            yield from self.bridge().iter_rows(table, batch)
            return
        with self.db.cursor(pymysql.cursors.SSCursor) as cur:
            cur.execute(f"SELECT * FROM `{table}`")
            cols = [d[0] for d in cur.description]
            while True:
                rows = cur.fetchmany(batch)
                yield cols, list(rows)
                if len(rows) < batch:
                    return

    def scalar(self, sql: str, args=None):
        rows = self.query(sql, args)
        if not rows:
            return None
        return next(iter(rows[0].values()))

    def execute(self, sql: str, args=None, replace: bool = True) -> int:
        """Run a write statement. replace=False when the caller already replaced #__ (quote-aware)."""
        sql = self._sql(sql) if replace else sql
        if self.db_via == "http":
            self._last_write = time.time()
            return self.bridge(write=True).execute(sql, args)
        with self.db.cursor() as cur:
            n = cur.execute(sql, args)
        self.db.commit()
        return n

    def table_exists(self, name: str) -> bool:
        return bool(self.query("SHOW TABLES LIKE %s", (self._sql(name),)))


def redact(cfg: dict[str, str]) -> dict[str, str]:
    return {k: ("[redacted]" if k.lower() in SECRET_KEYS else v) for k, v in cfg.items()}


def warn(msg: str) -> None:
    print(f"[warn] {msg}", file=sys.stderr)
