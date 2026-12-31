"""`jmig <site> run`: the runbook as a resumable, self-healing pipeline.

One invocation performs one upgrade stage (or all remaining ones with --all):

  preflight → backup_db → akeeba → snapshot_pre → audit_pre → heal_pre → gate → parity
  → package → offline → upgrade → post_cache → db_fix → audit_post → online
  → snapshot_post → compare → summary

* Automatic steps run unattended. Transient SFTP/DB/HTTP failures reconnect and retry.
* Known problems are fixed automatically (JMIG_AUTO_HEAL), each with an undo record.
* Manual steps (PHP version in the IONOS panel, clicking Joomla Update, Database Fix,
  starting an Akeeba backup) print instructions and then poll until the change is
  detected. You never have to come back and press Enter.
* State is saved after every step: rerunning the same command resumes where it stopped.
* Everything is logged to reports/<site>/runs/<stage>/run.log (secrets masked).
"""
from __future__ import annotations

import datetime as dt
import gzip
import json
import re
import socket
import sys
import time
import traceback
from pathlib import Path
from typing import Callable, Optional

import paramiko
import pymysql
import requests

from . import knowledge as K
from . import snapshot as S
from .audit import Audit, save as save_audit
from .config import REPORTS_DIR, Site, timestamp
from .fixes import Fixer
from .log import notify, setup as setup_log
from .remote import ConnectError, Remote

TRANSIENT = (socket.timeout, TimeoutError, ConnectionError, EOFError, paramiko.SSHException, ConnectError,
             requests.ConnectionError, requests.Timeout)
TRANSIENT_MYSQL = {2003, 2006, 2013, 2055}
RETRIES = 3
DEFAULT_HEAL = "paths,cache,update-sites,utf8mb4,removed-api,schema-resume,template-compat,no-passwordless"

STEPS = ["preflight", "backup_db", "akeeba", "akeeba_download", "snapshot_pre", "audit_pre", "heal_pre", "gate", "parity",
         "package", "offline", "upgrade", "update_log", "post_cache", "heal_post", "db_fix", "audit_post", "online",
         "snapshot_post", "compare", "visual", "summary"]


class NeedsAttention(Exception):
    """Stop the run: a person has to decide or do something. Rerun to resume."""


class Skip(Exception):
    """Step not applicable."""


def _now() -> str:
    return dt.datetime.now().isoformat(timespec="seconds")


def _vtuple(v: str) -> tuple:
    return tuple(int(x) for x in re.findall(r"\d+", v)[:3])


def stage_for(version: str) -> Optional[str]:
    """Next stage target for a version (None when on the final major)."""
    major, minor = _vtuple(version)[:2]
    if major == 3:
        return "3.10" if minor < 10 else "4.4"  # 3.10 (latest J3) is required before the jump to J4
    if major == 4:
        return "4.4" if minor < 4 else "5.4"
    if major == 5:
        return "5.4" if minor < 4 else "6"
    return None


STALL_SECONDS = 180


class _Stalled(Exception):
    def __init__(self, session):
        self.session = session


def _quiet_for(ts: str) -> float:
    """Seconds since a Joomla log timestamp (0 if unparseable)."""
    try:
        t = dt.datetime.fromisoformat(ts)
    except ValueError:
        return 0
    if t.tzinfo is None:
        t = t.replace(tzinfo=dt.timezone.utc)
    return (dt.datetime.now(dt.timezone.utc) - t).total_seconds()


def _blocks_minor_update(f) -> bool:
    """Audit blockers that matter for a J3 minor update (the rest are about J4 and wait for the 4.4 stage)."""
    return f.area in ("paths", "files") or (f.area == "database" and f.title.startswith("Cannot reach"))


def reached(version: str, stage: str) -> bool:
    v = _vtuple(version)
    return v[0] >= 6 if stage == "6" else v[:2] >= _vtuple(stage)[:2]


def is_transient(exc: BaseException) -> bool:
    if isinstance(exc, pymysql.err.OperationalError):
        return bool(exc.args) and exc.args[0] in TRANSIENT_MYSQL
    return isinstance(exc, TRANSIENT)


def is_prod(site: Site) -> bool:
    from .config import site_role
    return site_role(site) == "prod"


def run_dir(site: Site, stage: str) -> Path:
    d = site.subdir("runs") / stage
    d.mkdir(parents=True, exist_ok=True)
    return d


def load_state(site: Site, stage: str) -> Optional[dict]:
    f = run_dir(site, stage) / "state.json"
    return json.loads(f.read_text()) if f.exists() else None


def open_runs(site: Site) -> list[dict]:
    out = []
    for f in sorted((REPORTS_DIR / site.name / "runs").glob("*/state.json"), key=lambda p: p.stat().st_mtime):
        st = json.loads(f.read_text())
        out.append(st)
    return out


# ── Joomla packages ─────────────────────────────────────────────────────────
def find_update_package(stage: str) -> tuple[str, str]:
    """(version, download URL) of the latest stable Update package for a stage."""
    best = None
    for page in range(1, 6):
        r = requests.get("https://api.github.com/repos/joomla/joomla-cms/releases",
                         params={"per_page": 100, "page": page}, timeout=30,
                         headers={"Accept": "application/vnd.github+json", "User-Agent": "jmig"})
        r.raise_for_status()
        rel = r.json()
        if not rel:
            break
        for x in rel:
            tag = x.get("tag_name", "")
            if not re.fullmatch(r"\d+\.\d+\.\d+", tag) or x.get("prerelease") or x.get("draft"):
                continue
            if not (tag.startswith(stage + ".") if stage != "6" else tag.startswith("6.")):
                continue
            asset = next((a for a in x.get("assets", []) if a["name"].endswith("Update_Package.zip")
                          and "Stable" in a["name"]), None)
            if asset and (best is None or _vtuple(tag) > _vtuple(best[0])):
                best = (tag, asset["browser_download_url"])
    if not best:
        raise RuntimeError(f"No stable Update package found on GitHub for Joomla {stage}")
    return best


class Pipeline:
    def __init__(self, site: Site, yes: bool = False, no_wait: bool = False, acks: list[str] | None = None,
                 wait_timeout: int = 4 * 3600, accept_regressions: bool = False):
        self.site = site
        self.yes, self.no_wait = yes, no_wait
        self.acks = [a.strip() for a in (acks or []) + site.get("JMIG_ACK").split(",") if a.strip()]
        self.heal = {h.strip() for h in site.get("JMIG_AUTO_HEAL", DEFAULT_HEAL).split(",") if h.strip()}
        self.wait_timeout = wait_timeout
        self.accept_regressions = accept_regressions
        self.r: Optional[Remote] = None
        self.log = None
        self.state: dict = {}
        self.stage = ""

    # ── infrastructure ───────────────────────────────────────────────────────
    @property
    def dir(self) -> Path:
        return run_dir(self.site, self.stage)

    def save_state(self) -> None:
        (self.dir / "state.json").write_text(json.dumps(self.state, indent=2, default=str))

    def remote(self) -> Remote:
        if self.r is None:
            self.r = Remote(self.site)
        return self.r

    def reconnect(self) -> None:
        if self.r is not None:
            try:
                self.r.close()
            except Exception:
                pass
        self.r = None

    def artifact(self, key: str, value) -> None:
        self.state.setdefault("artifacts", {})[key] = str(value)

    def _step(self, name: str, fn: Callable[[], Optional[str]]) -> None:
        st = self.state["steps"].setdefault(name, {"status": "pending", "attempts": 0})
        if st["status"] in ("ok", "skipped"):
            self.log.info(f"✔ {name}: already done ({st.get('note', '')})")
            return
        st.update(status="running", started=_now())
        self.state["current_step"] = name
        self.save_state()
        self.log.info(f"▶ {name}")
        try:
            self._step_attempts(name, fn, st)
        finally:
            if self.r is not None:
                self.r.end_writes()  # a step never leaves a read-write bridge behind (e.g. while waiting for you)

    def _step_attempts(self, name: str, fn: Callable[[], Optional[str]], st: dict) -> None:
        for attempt in range(1, RETRIES + 1):
            st["attempts"] += 1
            try:
                note = fn() or ""
                st.update(status="ok", ended=_now(), note=note)
                self.save_state()
                self.log.info(f"✔ {name}: {note}" if note else f"✔ {name}")
                return
            except Skip as s:
                st.update(status="skipped", ended=_now(), note=str(s))
                self.save_state()
                self.log.info(f"– {name}: skipped ({s})")
                return
            except NeedsAttention as na:
                st.update(status="needs-attention", ended=_now(), note=str(na))
                self.save_state()
                raise
            except ConnectError as exc:
                err = exc
            except SystemExit as exc:  # clean, explained failure from lower layers
                st.update(status="failed", ended=_now(), note=str(exc))
                self.save_state()
                raise NeedsAttention(f"{name}: {exc}")
            except Exception as exc:
                err = exc
                if not is_transient(exc):
                    self.log.debug(traceback.format_exc())
                    st.update(status="failed", ended=_now(), note=f"{type(exc).__name__}: {exc}")
                    self.save_state()
                    raise NeedsAttention(f"{name} failed: {type(exc).__name__}: {exc} (details in {self.dir/'run.log'})")
            delay = 5 * 3 ** (attempt - 1)
            self.log.warning(f"{name}: transient error ({type(err).__name__}: {err}); reconnecting, "
                             f"retry {attempt}/{RETRIES - 1} in {delay}s" if attempt < RETRIES else
                             f"{name}: transient error persisted ({err})")
            self.reconnect()
            if attempt < RETRIES:
                time.sleep(delay)
        st.update(status="failed", ended=_now(), note=f"gave up after {RETRIES} attempts: {err}")
        self.save_state()
        raise NeedsAttention(f"{name}: connection kept failing ({err}). Check network/VPN and rerun to resume.")

    def wait_for(self, what: str, instructions: list[str], check: Callable[[], tuple[bool, str]],
                 interval: int = 20, timeout: Optional[int] = None) -> str:
        ok, detail = check()
        if ok:
            return detail
        self.log.warning(f"ACTION NEEDED: {what}")
        for line in instructions:
            self.log.warning(f"    {line}")
        self.log.info(f"    (jmig is watching for this every {interval}s: {detail}. Ctrl-C is safe; rerun resumes.)")
        notify(self.site, f"jmig {self.site.name}: action needed", what)
        st = self.state["steps"][self.state["current_step"]]
        st["status"] = "waiting"
        st["waiting_for"] = what
        self.save_state()
        if self.no_wait:
            raise NeedsAttention(f"{what} (rerun when done)")
        start, last_note = time.time(), time.time()
        timeout = timeout or self.wait_timeout
        while True:
            time.sleep(interval)
            try:
                ok, detail = check()
            except Exception as exc:
                if is_transient(exc) or isinstance(exc, ConnectError):
                    self.log.debug(f"check failed transiently ({exc}); reconnecting")
                    self.reconnect()
                    continue
                raise
            if ok:
                self.log.info(f"detected: {detail}")
                notify(self.site, f"jmig {self.site.name}", f"Detected: {what}. Continuing.")
                st["status"] = "running"
                st.pop("waiting_for", None)
                return detail
            if time.time() - last_note > 300:
                self.log.info(f"    still waiting for: {what} ({detail})")
                last_note = time.time()
            if time.time() - start > timeout:
                raise NeedsAttention(f"timed out after {timeout // 60} min waiting for: {what}")

    # ── orchestration ────────────────────────────────────────────────────────
    def run(self, all_stages: bool = False, restart: bool = False) -> int:
        while True:
            rc = self.run_stage(restart=restart)
            restart = False
            if rc != 0 or not all_stages:
                return rc
            if self.state.get("regressions") and not self.accept_regressions:
                self.log.warning(f"Stopping before the next stage: {self.state['regressions']} regressions to review "
                                 f"({self.dir/'compare.txt'}). Rerun with --accept-regressions to continue anyway.")
                return 2
            if self.state.get("final"):
                return 0

    def _pick_stage(self) -> tuple[str, Optional[dict]]:
        for st in reversed(open_runs(self.site)):
            if st.get("status") not in ("complete",):
                return st["stage"], st
        version = self.remote().joomla_version() or "?"
        stage = stage_for(version)
        if stage is None:
            return "", None
        return stage, load_state(self.site, stage)

    def run_stage(self, restart: bool = False) -> int:
        bootstrap_log = self.site.subdir("runs") / "jmig.log"
        self.log, self.redact = setup_log(self.site, bootstrap_log)
        try:
            stage, existing = self._pick_stage()
        except NeedsAttention as na:
            self.log.error(str(na))
            return 1
        if not stage:
            v = self.remote().joomla_version()
            self.log.info(f"{self.site.name} is on Joomla {v}: nothing left to upgrade. "
                          "Enable automated core updates (System → Global Configuration → Joomla Update).")
            self.state = {"final": True}
            self.reconnect()
            return 0
        self.stage = stage
        if existing and existing.get("status") == "complete" and not restart:
            self.state = existing
            self.log.info(f"Stage {stage} already complete for {self.site.name}.")
            return 0
        if existing and restart:
            (self.dir / "state.json").rename(self.dir / f"state-{timestamp()}.json")
            existing = None
        self.log, self.redact = setup_log(self.site, self.dir / "run.log")
        self.state = existing or {"site": self.site.name, "stage": stage, "created": _now(), "status": "running",
                                  "steps": {}, "artifacts": {}}
        self.state["status"] = "running"
        self.state.pop("attention", None)
        self.log.info("=" * 72)
        self.log.info(f"jmig run: {self.site.name} ({'prod' if is_prod(self.site) else 'dev'}) → Joomla {stage}  "
                      f"({'resuming' if existing else 'new run'})")
        if is_prod(self.site):
            from .config import dev_twin
            self.log.info(f"rehearsed on: {dev_twin(self.site)}")  # validates JMIG_DEV_SITE up front
        self.log.info(f"log: {self.dir/'run.log'}")
        self.log.info(f"auto-heal: {', '.join(sorted(self.heal)) or 'off'}; acknowledged: {', '.join(self.acks) or 'none'}")
        self.save_state()
        try:
            for name in STEPS:
                self._step(name, getattr(self, f"step_{name}"))
            self.state["status"] = "complete"
            self.state.pop("current_step", None)
            self.save_state()
            return 0
        except NeedsAttention as na:
            self.state["status"] = "needs-attention"
            self.state["attention"] = str(na)
            self.save_state()
            self.log.error(f"STOPPED: {na}")
            self.log.error(f"Fix the above, then rerun: pipenv run jmig {self.site.name} run   (resumes at "
                           f"'{self.state.get('current_step')}')")
            notify(self.site, f"jmig {self.site.name}: stopped", str(na)[:200])
            return 1
        except KeyboardInterrupt:
            st = self.state["steps"].get(self.state.get("current_step", ""), {})
            if st.get("status") in ("running", "waiting"):
                st["status"] = "interrupted"
            self.state["status"] = "interrupted"
            self.save_state()
            self.log.warning(f"Interrupted. State saved; rerun `pipenv run jmig {self.site.name} run` to resume.")
            return 130
        finally:
            self.reconnect()

    # ── steps ────────────────────────────────────────────────────────────────
    def step_preflight(self):
        r = self.remote()
        v = r.joomla_version()
        if not v:
            raise NeedsAttention(f"No Joomla found at {self.site.web_root}; check JMIG_WEB_ROOT (try `jmig {self.site.name} locate`).")
        self.state.setdefault("start_version", v)
        cfg = r.joomla_config()
        self.redact.add(cfg.get("password", ""))
        self.redact.add(cfg.get("secret", ""))
        dbv = r.scalar("SELECT VERSION()")
        resp = requests.get(self.site.url + "/", timeout=30)
        return f"Joomla {v}, DB {dbv}, site HTTP {resp.status_code}"

    def step_backup_db(self):
        from .backup import dump
        path = dump(self.remote(), self.site, f"pre-{self.stage}", progress=self.log.debug)
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            creates = sum(1 for line in fh if line.startswith("CREATE TABLE"))
        expected = self.remote().scalar(
            "SELECT COUNT(*) FROM information_schema.TABLES WHERE TABLE_SCHEMA = DATABASE() "
            "AND TABLE_TYPE = 'BASE TABLE' AND TABLE_NAME LIKE %s", (self.remote().prefix.replace("_", "\\_") + "%",))
        if creates != expected:
            raise RuntimeError(f"backup verification failed: {creates} tables in dump, {expected} in DB")
        self.artifact("db_backup", path)
        return f"{path.name} ({path.stat().st_size / 1e6:.1f} MB, {creates} tables verified)"

    # Akeeba records every backup in its own table: 8.x (J3) and 9+ (J4+)
    AKEEBA_TABLES = ("#__ak_stats", "#__akeebabackup_backups")

    def _akeeba_table(self) -> Optional[str]:
        return next((t for t in self.AKEEBA_TABLES if self.remote().table_exists(t)), None)

    def _akeeba_baseline(self, st: dict) -> None:
        """Remember which backups already exist: the newest id, the table it's in, and when (UTC)."""
        table = self._akeeba_table()
        st["after_id"] = int(self.remote().scalar(f"SELECT COALESCE(MAX(id), 0) FROM {table}") or 0) if table else 0
        st["akeeba_table"] = table
        st["baseline_utc"] = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        self.save_state()

    def _akeeba_since(self, st: dict) -> str:
        """UTC time the baseline was taken. Runs saved before it was recorded fall back to the end of the
        DB dump step, which always runs just before this one."""
        if st.get("baseline_utc"):
            return st["baseline_utc"]
        ended = self.state["steps"].get("backup_db", {}).get("ended") or self.state.get("created")
        return dt.datetime.fromisoformat(ended).astimezone(dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

    def _akeeba_check(self, st: dict) -> tuple[bool, str]:
        # Re-resolved on every poll: upgrading Akeeba 8 → 9+ while jmig waits swaps #__ak_stats for
        # #__akeebabackup_backups, whose ids restart at 1.
        table = self._akeeba_table()
        if not table:
            return False, "no Akeeba backup table (Akeeba being reinstalled?)"
        switched = st.get("akeeba_table") not in (None, table) or (
            st.get("akeeba_table") is None  # saved by an older jmig: table unknown, so check the id is possible
            and int(self.remote().scalar(f"SELECT COALESCE(MAX(id), 0) FROM {table}") or 0) < st["after_id"])
        if switched:  # ids from the old table mean nothing here: go by start time instead (backupstart is UTC)
            rows = self.remote().query(f"SELECT * FROM {table} WHERE backupstart >= %s ORDER BY id DESC LIMIT 1",
                                       (self._akeeba_since(st),))
        else:
            rows = self.remote().query(
                f"SELECT * FROM {table} WHERE id > %s ORDER BY id DESC LIMIT 1", (st["after_id"],))  # columns vary by version
        if not rows:
            return False, "no new Akeeba backup yet"
        b = rows[0]
        if b["status"] == "run":
            return False, f"backup #{b['id']} in progress (started {b['backupstart']} UTC)"
        if b["status"] == "fail":
            raise NeedsAttention(f"Akeeba reports backup #{b['id']} FAILED. Check Akeeba's log "
                                 "(Components → Akeeba Backup → View Log), fix the cause, and run Backup Now again.")
        if b["status"] != "complete":
            return False, f"backup #{b['id']} status {b['status']!r}"
        # complete: confirm the archive really is on the server and isn't empty
        path = b.get("absolute_path") or ""
        st = self.remote().sftp.stat(self.remote().server_to_sftp(path)) if path else None
        if not st or not st.st_size:
            raise NeedsAttention(f"Akeeba says backup #{b['id']} completed, but its archive isn't on the server "
                                 f"({path or 'no path recorded'}). Check Akeeba's Manage Backups page.")
        parts = int(b.get("multipart") or 1)
        self.artifact("akeeba_archive", path)
        return True, (f"Akeeba backup #{b['id']} complete: {b['archivename']} "
                      f"({(b.get('total_size') or st.st_size) / 1e6:.1f} MB{f', {parts} parts' if parts > 1 else ''})")

    def step_akeeba(self):
        if self.site.get("JMIG_SKIP_AKEEBA") in ("1", "true", "yes"):
            raise Skip("JMIG_SKIP_AKEEBA is set; only the DB dump protects this stage")
        table = self._akeeba_table()
        if not table:
            raise NeedsAttention("Akeeba Backup isn't installed (no #__ak_stats / #__akeebabackup_backups table). "
                                 "Install it, or set JMIG_SKIP_AKEEBA=1 to rely on the DB dump only.")
        st = self.state["steps"]["akeeba"]
        if "after_id" not in st:  # remember the baseline so a resumed run still recognises the new backup
            self._akeeba_baseline(st)
        url = self.site.get("JMIG_AKEEBA_FRONTEND_URL")
        if url:
            self.redact.add(url)
            self.log.info("starting Akeeba front-end backup…")
            for i in range(1000):
                body = requests.get(url, timeout=600).text
                if "200 OK" in body:
                    break
                if "500 ERROR" in body or "403" in body[:20]:
                    raise RuntimeError(f"Akeeba front-end backup failed: {body[:200]}")
            else:
                raise RuntimeError("Akeeba front-end backup didn't finish")
        component = "com_akeeba" if table == "#__ak_stats" else "com_akeebabackup"
        return self.wait_for(
            "an Akeeba backup",
            [f"Open {self.site.url}/administrator/index.php?option={component}&view=Backup",
             "Click 'Backup Now' and let it finish.",
             "jmig watches Akeeba's backup records and continues when the backup is complete."],
            check=lambda: self._akeeba_check(st), interval=20)

    def step_akeeba_download(self):
        """Copy the Akeeba archive (all parts) to this machine, resumably, and verify it."""
        import posixpath
        import shutil
        import stat as _stat
        if self.site.get("JMIG_AKEEBA_DOWNLOAD", "1") in ("0", "false", "no"):
            raise Skip("JMIG_AKEEBA_DOWNLOAD=0")
        abs_path = self.state.get("artifacts", {}).get("akeeba_archive")
        if not abs_path:
            raise Skip("no Akeeba archive from this run (akeeba step skipped)")
        r = self.remote()
        remote_main = r.server_to_sftp(abs_path)
        rdir, main = posixpath.split(remote_main)
        stem, ext = posixpath.splitext(main)
        part_re = re.compile(re.escape(stem) + r"\.[a-z]\d{2}$")
        entries = {a.filename: a for a in r.sftp.listdir_attr(rdir)}
        parts = sorted(n for n in entries if part_re.match(n)) + [main]
        if main not in entries:
            raise NeedsAttention(f"Akeeba archive {remote_main} is no longer on the server")
        total = sum(entries[n].st_size or 0 for n in parts)
        dest = self.site.subdir("backups") / "akeeba" / self.stage
        dest.mkdir(parents=True, exist_ok=True)
        dest.chmod(0o700)
        have = sum((dest / n).stat().st_size for n in parts if (dest / n).exists())
        free = shutil.disk_usage(dest).free
        if free < (total - have) * 1.1:
            raise NeedsAttention(f"Not enough local disk space for the Akeeba archive: need "
                                 f"{(total - have) / 1e9:.1f} GB, have {free / 1e9:.1f} GB free in {dest}")
        self.log.info(f"downloading Akeeba archive: {len(parts)} file(s), {total / 1e6:.1f} MB → {dest}")
        for n in parts:
            size = entries[n].st_size or 0
            local = dest / n
            done = local.stat().st_size if local.exists() else 0
            if done == size:
                self.log.debug(f"{n}: already complete")
                continue
            if done > size:
                local.unlink()
                done = 0
            if done:
                self.log.info(f"{n}: resuming at {done / 1e6:.1f} of {size / 1e6:.1f} MB")
            with r.sftp.open(posixpath.join(rdir, n), "rb") as src, open(local, "ab") as out:
                src.seek(done)
                src.prefetch(size)
                last = 0
                while True:
                    chunk = src.read(1 << 20)
                    if not chunk:
                        break
                    out.write(chunk)
                    done += len(chunk)
                    if size and done * 10 // size > last:
                        last = done * 10 // size
                        self.log.info(f"    {n}: {done * 100 // size}% ({done / 1e6:.0f}/{size / 1e6:.0f} MB)")
            local.chmod(0o600)
            if local.stat().st_size != size:
                raise ConnectionError(f"{n}: got {local.stat().st_size} of {size} bytes")  # transient → resume
        magic = (dest / main).open("rb").read(3)
        expected = {".jpa": b"JPA", ".zip": b"PK\x03", ".jps": b"JPS"}.get(ext.lower())
        if expected and not magic.startswith(expected[:2]):
            raise NeedsAttention(f"{dest / main} doesn't look like a {ext} archive (header {magic!r})")
        self.artifact("akeeba_local", dest / main)
        return f"{len(parts)} file(s), {total / 1e6:.1f} MB verified in {dest}"

    def _snapshot(self, label: str) -> dict:
        snap = S.crawl(self.site, progress=self.log.debug)
        path = S.save(self.site, snap, label)
        self.artifact(f"snapshot_{label}", path)
        for shot in S.screenshots(self.site, label):
            self.artifact(f"screenshot_{shot.stem}", shot)
        for issue in snap.get("style_issues", []):
            self.log.warning(f"    home page: {issue}")
        return snap

    def step_snapshot_pre(self):
        snap = self._snapshot(f"pre-{self.stage}")
        self._capture_pages(snap, f"pre-{self.stage}")
        errs = sum(1 for p in snap["pages"].values() if p.get("errors"))
        return f"{len(snap['pages'])} pages, {errs} with errors, {len(snap['broken_images'])} broken images"

    def _capture_pages(self, snap: dict, label: str) -> None:
        """Screenshot + structure of every page, kept as the baseline for the visual step."""
        from . import visual as V
        if not V.chrome():
            self.log.warning("no Chrome/Chromium found: page screenshots skipped (structure checks still run)")
        paths = V.site_paths(snap, self.site.url)
        self.log.info(f"capturing {len(paths)} pages for the visual baseline…")
        V.capture(self.site.url, paths, self.site.subdir("visual") / label, progress=self.log.debug)
        self.artifact(f"visual_{label}", self.site.subdir("visual") / label)

    def step_visual(self):
        """Every page after the upgrade vs before it (or vs JMIG_REFERENCE_URL): screenshots, structure, JS."""
        from . import visual as V
        ref = self.site.get("JMIG_REFERENCE_URL") or None
        base_dir = self.site.subdir("visual") / f"pre-{self.stage}"
        if not ref and not (base_dir / "capture.json").exists():
            raise Skip("no pre-upgrade page capture for this stage (run started before this step existed)")
        post = S.load(self.site, f"post-{self.stage}")
        pre = S.load(self.site, f"pre-{self.stage}")
        paths = sorted(set(V.site_paths(post, self.site.url)) | set(V.site_paths(pre, self.site.url)))
        res = V.run(self.site, paths, f"{self.stage}-post", reference=ref, baseline_dir=base_dir,
                    progress=self.log.debug)
        c = res["counts"]
        self.artifact("visual_report", res["report"])
        for r in res["rows"]:
            if r["verdict"] != "OK":
                (self.log.error if r["verdict"] == "PROBLEM" else self.log.warning)(
                    f"    {r['verdict']} {r['path'] or '/'}: {'; '.join(r['reasons'][:3])}")
        self.state["visual"] = c
        self.state["regressions"] = self.state.get("regressions", 0) + c["PROBLEM"]
        note = f"PROBLEM {c['PROBLEM']}, REVIEW {c['REVIEW']}, OK {c['OK']} → {res['report']}"
        if c["PROBLEM"] and not self.accept_regressions:
            st = self.state["steps"]["visual"]
            st["note"] = note
            raise NeedsAttention(f"{c['PROBLEM']} page(s) broken after the upgrade. Open {res['report']}, fix "
                                 f"(`jmig {self.site.name} diagnose <page>` helps), then rerun; or rerun with "
                                 f"--accept-regressions.")
        return note

    def _audit(self, label: str) -> Audit:
        self.remote().invalidate_config()
        au = Audit(self.remote(), self.site, probe_php=True, check_update_sites=True)
        au.run()
        md, js = save_audit(au, self.site, label)
        self.artifact(f"audit_{label}", md)
        c = au.summary()
        self.log.info(f"audit {label}: {c.get('BLOCKER', 0)} blockers, {c.get('WARN', 0)} warnings → {md}")
        for f in au.findings:
            if f.level == "BLOCKER":
                self.log.info(f"    BLOCKER [{f.area}] {f.title}")
        return au

    def step_audit_pre(self):
        self.pre_audit = self._audit(f"initial-{self.stage}")
        c = self.pre_audit.summary()
        return f"{c.get('BLOCKER', 0)} blockers, {c.get('WARN', 0)} warnings"

    def _heal(self, au: Audit, include_cache: bool = True, skip: frozenset = frozenset()) -> list[str]:
        """Apply the enabled auto-heals that this audit calls for (except those in `skip`)."""
        done = []
        heal = self.heal - set(skip)

        def fixer():
            return Fixer(self.remote(), self.site, apply=True, log=self.log.info)

        if "paths" in heal and any(f.area == "paths" and f.level == "BLOCKER" for f in au.findings):
            fixer().paths()
            done.append("paths")
        if "update-sites" in heal and any(f.area == "updates" and "unreachable" in f.title for f in au.findings):
            fixer().disable_update_sites(unreachable=True)
            done.append("update-sites")
        if "utf8mb4" in heal and au.facts.get("non_utf8mb4_third_party"):
            fixer().utf8mb4([t["table"] for t in au.facts["non_utf8mb4_third_party"]])
            done.append("utf8mb4")
        if "orphans" in heal and au.orphans:
            fixer().remove_orphans()
            done.append("orphans")
        if "disable-incompatible" in heal and self.stage == "4.4":
            ids = [int(e["extension_id"]) for e in au.third_party
                   if any(k in K.EXTENSION_HINTS.get(e["element"], "") for k in ("no official J4", "discontinued"))
                   and int(e["enabled"])]
            if ids:
                fixer().disable_ext(ids)
                done.append(f"disabled {ids}")
        if ("removed-api" in heal and au.facts.get("removed_api_plugins")
                and int(self.stage.split(".")[0]) > au.major):  # only on the step that crosses into the new major
            hits = au.facts["removed_api_plugins"]
            res = fixer().removed_api(hits)
            for h in hits:
                if h["extension_id"] in res["disabled"]:
                    self.log.warning(f"    disabled {h['folder']}/{h['element']}: calls {h['why']}; "
                                     "re-enable once it has a version for the new Joomla")
            done.append(f"removed-api (repaired {res['repaired']}, disabled {res['disabled']})")
        if include_cache and "cache" in heal:
            fixer().clear_cache()
            done.append("cache")
        return done

    def step_heal_pre(self):
        au = getattr(self, "pre_audit", None) or self._audit(f"initial-{self.stage}")
        return ", ".join(self._heal(au)) or "nothing to heal"

    def _php_check(self, lo: tuple) -> tuple[bool, str]:
        v = self.remote().php_probe("echo json_encode(['php' => PHP_VERSION]);")["php"]
        return _vtuple(v)[:2] >= lo, f"PHP is {v}"

    def _acked(self, f) -> bool:
        if f.area == "extensions" and "functions Joomla" in f.title and "removed-api" in self.heal:
            return True  # healed (disabled) before the upgrade
        for a in self.acks:
            area, _, text = a.partition(":")
            if f.area == area and (not text or text.lower() in f.title.lower()):
                return True
        if f.area == "templates" and self.stage == "4.4" and "template-compat" in self.heal:
            return True  # the template's code is repaired after the upgrade (heal_post)
        return False

    def step_gate(self):
        healed_in_gate: list[str] = []
        for _ in range(4):
            au = self._audit(f"pre-{self.stage}")
            # self-heal anything fixable that's still (or newly) reported, then re-audit
            done = self._heal(au, include_cache=False, skip=frozenset(healed_in_gate))
            if done:
                healed_in_gate += done
                self.log.info(f"gate: auto-healed {', '.join(done)}; re-auditing")
                continue
            self.artifact("audit_pre_json", sorted(self.site.subdir("audits").glob(f"audit-*-pre-{self.stage}.json"))[-1])
            blockers = [f for f in au.findings if f.level == "BLOCKER"]
            if self.stage == "3.10":
                later = [f for f in blockers if not _blocks_minor_update(f)]
                for f in later:
                    self.log.info(f"    for the 4.4 stage (not needed for 3.10): [{f.area}] {f.title}")
                blockers = [f for f in blockers if _blocks_minor_update(f)]
            php_block = [f for f in blockers if f.area == "php" and f.title.startswith("PHP ")]
            win = K.php_window(au.major, au.next_target)
            if php_block and win and self.stage != "3.10":
                lo, hi = win
                target = ".".join(map(str, hi or lo))
                self.wait_for(f"PHP {target} for the {self.stage} step",
                              [f"IONOS control panel → Hosting → PHP settings for this site's folder ({self.site.web_root})",
                               f"Set PHP to {target}. jmig re-checks automatically."],
                              check=lambda: self._php_check(lo), interval=30)
                continue  # re-audit with the new PHP
            for f in au.findings:
                if f.area == "php" and f.level == "WARN" and "supports PHP up to" in f.action:
                    self.log.warning(f"PHP: {f.action} (continuing: upgrade-until-it-breaks policy)")
            remaining = [f for f in blockers if not self._acked(f)]
            acked = [f for f in blockers if self._acked(f)]
            for f in acked:
                self.log.info(f"    acknowledged: [{f.area}] {f.title}")
            if remaining:
                lines = "\n".join(f"  - [{f.area}] {f.title}"
                                  + "".join(f"\n      {d}" for d in f.detail[:5])
                                  + (f"\n      → {f.action}" if f.action else "")
                                  for f in remaining)
                raise NeedsAttention(
                    f"{len(remaining)} blocker(s) need a decision:\n{lines}\n"
                    f"  Fix them, or acknowledge one with --ack <area>[:<text>] (or JMIG_ACK) if you accept the risk.")
            return f"clear ({len(acked)} acknowledged)"
        raise NeedsAttention("the gate kept finding new problems after several heal/re-audit rounds; see the audit report")

    def step_parity(self):
        if not is_prod(self.site):
            raise Skip("not a prod site")
        from .parity import compare, latest_audit
        from .config import dev_twin
        dev = dev_twin(self.site)
        dev_state = None
        f = REPORTS_DIR / dev / "runs" / self.stage / "state.json"
        if f.exists():
            dev_state = json.loads(f.read_text())
        if not dev_state or dev_state.get("status") != "complete":
            raise NeedsAttention(f"Rehearse this stage on {dev} first: `pipenv run jmig {dev} run` "
                                 f"(its {self.stage} run is {dev_state.get('status') if dev_state else 'missing'}).")
        dev_f = latest_audit(dev, f"pre-{self.stage}")
        prod_f = Path(self.state["artifacts"]["audit_pre_json"])
        results, _ = compare(dev_f, prod_f)
        for level, msg in results:
            (self.log.warning if level in ("BLOCKER", "WARN") else self.log.info)(f"    parity {level}: {msg}")
        blockers = [m for lvl, m in results if lvl == "BLOCKER"]
        if blockers:
            raise NeedsAttention("prod differs from what dev rehearsed:\n" + "\n".join(f"  - {b}" for b in blockers))
        return f"matches {dev} ({dev_f.name})"

    def step_package(self):
        v, url = find_update_package(self.stage)
        dest_dir = REPORTS_DIR / "_packages"
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / url.rsplit("/", 1)[1]
        if not dest.exists() or dest.stat().st_size == 0:
            self.log.info(f"downloading {url}")
            with requests.get(url, stream=True, timeout=120) as resp:
                resp.raise_for_status()
                tmp = dest.with_suffix(".part")
                with open(tmp, "wb") as fh:
                    for chunk in resp.iter_content(1 << 20):
                        fh.write(chunk)
                tmp.rename(dest)
        import zipfile
        if not zipfile.is_zipfile(dest):
            dest.unlink()
            raise RuntimeError(f"downloaded package isn't a valid zip: {dest}")
        self.artifact("package", dest)
        self.state["package_version"] = v
        return f"Joomla {v}: {dest}"

    def _set_offline(self, offline: bool) -> str:
        r = self.remote()
        raw = r.read_text("configuration.php")
        m = re.search(r"(public\s+\$offline\s*=\s*)([^;]+);", raw)
        if not m:
            raise RuntimeError("couldn't find $offline in configuration.php")
        cur = m.group(2).strip()
        quoted = cur.startswith("'")
        new_val = ("'1'" if offline else "'0'") if quoted else ("true" if offline else "false")
        if cur == new_val:
            return f"already {'offline' if offline else 'online'}"
        bak = self.site.subdir("backups") / f"configuration-{timestamp()}.php"
        bak.write_text(raw)
        bak.chmod(0o600)
        Fixer(r, self.site, apply=True, log=self.log.debug)._write_protected(
            "configuration.php", (raw[:m.start(2)] + new_val + raw[m.end(2):]).encode())
        return f"site set {'offline' if offline else 'online'} (previous configuration.php: {bak.name})"

    def _offline_wanted(self) -> bool:
        default = "1" if is_prod(self.site) else "0"
        return self.site.get("JMIG_OFFLINE_DURING_UPGRADE", default) in ("1", "true", "yes")

    def step_offline(self):
        if not self._offline_wanted():
            raise Skip("JMIG_OFFLINE_DURING_UPGRADE is off (default for dev)")
        if reached(self.remote().joomla_version() or "0", self.stage):
            raise Skip("already upgraded")
        return self._set_offline(True)

    def _upgrade_instructions(self) -> list[str]:
        pkg = self.state["artifacts"].get("package", "<package>")
        admin = f"{self.site.url}/administrator/index.php?option=com_joomlaupdate"
        if self.stage == "3.10":
            return [f"1. Log in and open {admin} (Components → Joomla! Update)",
                    "2. If it offers Joomla 3.10.x: click 'Install the Update'.",
                    f"   Otherwise: 'Upload & Update' tab → choose {pkg} → Upload & Install.",
                    "3. Wait for the 'Update completed' page.",
                    "jmig is watching for Joomla 3.10 and will continue by itself."]
        if self.stage == "4.4":
            return [f"1. Log in and open {admin}",
                    "2. Check the 'Pre-Update Check' tab (acknowledged items are expected).",
                    f"3. 'Upload & Update' tab → choose {pkg} → Upload & Install.",
                    "4. Log in again when Joomla asks, and wait for the 'Update completed' page.",
                    f"jmig is watching for Joomla {self.stage} and will continue by itself."]
        return [f"1. Log in and open {admin} (System → Update → Joomla)",
                f"2. 'Upload & Update' tab → choose {pkg} → Upload & Install.",
                "   (If Joomla first offers a minor update within your current version, that's fine: do it,",
                f"    then upload the package. jmig waits until it sees Joomla {self.stage}.)",
                f"jmig is watching for Joomla {self.stage} and will continue by itself."]

    def step_upgrade(self):
        def check():
            v = self.remote().joomla_version() or "?"
            return reached(v, self.stage), f"Joomla {v}"
        detail = self.wait_for(f"the Joomla Update to {self.stage} (manual click)", self._upgrade_instructions(),
                               check=check, interval=20)
        self.state["upgraded_version"] = detail
        return detail

    def step_update_log(self):
        """Joomla Update can report success while its database updates stopped partway. Check its log."""
        from . import schema as SC
        sess = SC.last_session(self.remote())
        if not sess:
            raise Skip("no Joomla Update session in the log (upgrade done another way?)")
        if not (sess.complete_line or sess.incomplete or sess.errors):
            # The version file changes before Joomla runs its database updates: wait for Joomla to finish.
            def finished():
                s = SC.last_session(self.remote())
                done = bool(s and (s.complete_line or s.incomplete or s.errors))
                if not done and s and _quiet_for(s.last_time) > STALL_SECONDS:
                    raise _Stalled(s)
                return done, "Joomla Update finished" if done else "Joomla Update still finalising (database updates)…"
            try:
                self.wait_for("Joomla Update to finish its database updates",
                              ["(no action needed; the update is still running)"], check=finished, interval=5, timeout=1800)
            except _Stalled as st:
                return self._finalise_again(st.session)
            sess = SC.last_session(self.remote())
        if not (sess.incomplete or sess.errors):
            return f"update log clean: {sess.old_version} → {sess.new_version}"
        for e in sess.errors[:3]:
            self.log.error(f"    Joomla Update: {e}")
        if "schema-resume" not in self.heal:
            raise NeedsAttention("Joomla's database update stopped partway (see above). Run "
                                 f"`pipenv run jmig {self.site.name} fix schema-resume --apply --via db`, then re-run "
                                 "Joomla's post-update steps (System → Update → Joomla → Reinstall core files).")
        if not self.state.get("schema_resumed"):
            from .backup import dump
            path = dump(self.remote(), self.site, f"pre-schema-resume-{self.stage}", progress=self.log.debug)
            self.log.info(f"database dumped before resuming: {path.name}")
            res = SC.resume(self.remote(), apply=True, log=self.log.info)
            self.state["schema_resumed"] = res
            self.save_state()
            self.log.info(f"resumed {res['files']} update file(s): {res['statements']} statement(s) run, "
                          f"{res['skipped']} already in place; core schema now {res['current']}")
        started = sess.started
        pkg = self.state.get("artifacts", {}).get("package", "the same Update package")
        self.wait_for(
            "Joomla's post-update steps to run once more (the failed update skipped some of them)",
            [f"Open {self.site.url}/administrator/index.php?option=com_joomlaupdate",
             "Use 'Reinstall Joomla core files' (or the 'Upload & Update' tab with the same version:",
             f"  {pkg}).",
             "jmig watches Joomla's update log and continues when a clean run is recorded.",
             "Note: Joomla keeps the earlier 'completed with errors' notice in your admin session and may show it",
             "again after this run. That's stale: log out and back in. jmig decides from the log, not the notice."],
            check=lambda: self._clean_update_after(started), interval=20)
        return f"database update resumed ({self.state['schema_resumed']['files']} files) and post-update steps re-run"

    def _finalise_again(self, sess) -> str:
        """Joomla's update stopped before finishing (usually an extension crashed it): the new files are in place,
        but its database updates and clean-up never ran. Find the cause, then have Joomla run the update again."""
        where = "before 'Finalising installation'" if not sess.finalising else "during its database updates"
        self.log.error(f"Joomla Update stopped {where} (log quiet since {sess.last_time}). "
                       "The files are new but the database wasn't updated.")
        for line in self._recent_core_errors():
            self.log.error(f"    Joomla error log: {line}")
        culprits = self._plugins_using_removed_api()
        if culprits:
            res = Fixer(self.remote(), self.site, apply=True, log=self.log.info).removed_api(culprits)
            for c in culprits:
                verb = "disabled" if c["extension_id"] in res["disabled"] else "repaired"
                self.log.warning(f"    {verb} {c['folder']}/{c['element']}: it calls {c['why']} (removed in Joomla 4)")
        pkg = self.state.get("artifacts", {}).get("package", "the same Update package")
        self.wait_for(
            "Joomla Update to run again and finish",
            [f"Open {self.site.url}/administrator/index.php?option=com_joomlaupdate",
             f"'Upload & Update' tab → choose {pkg} → Upload & Install (the same version again),",
             "  or 'Reinstall Joomla core files' if Joomla offers it.",
             "If the admin shows an error, it names the extension that broke the update: disable that one first",
             f"  (`pipenv run jmig {self.site.name} fix disable-ext --id N --apply --via db`).",
             "jmig watches Joomla's update log and continues when a complete run is recorded."],
            check=lambda: self._clean_update_after(sess.started), interval=20)
        return "Joomla Update re-run after it stopped partway" + (f"; disabled {len(culprits)} plugin(s)" if culprits else "")

    def _recent_core_errors(self, n: int = 3) -> list[str]:
        t = self.remote().read_text("administrator/logs/joomla_core_errors.php") or ""
        return [l.split("\t")[-1][:200] for l in t.splitlines() if l[:1].isdigit()][-n:]

    def _plugins_using_removed_api(self) -> list[dict]:
        """Enabled third-party plugins whose code calls functions the new Joomla removed (they crash every page)."""
        from .audit import scan_removed_api
        return scan_removed_api(self.remote(), int(self.stage.split(".")[0]))

    def _clean_update_after(self, started: str) -> tuple[bool, str]:
        from . import schema as SC
        s = SC.last_session(self.remote())
        if not s or s.started == started:
            return False, "no new Joomla Update run yet"
        if s.incomplete or s.errors:
            raise NeedsAttention("the re-run of Joomla's update also reported errors: " + "; ".join(s.errors[:2]))
        return (s.complete_line, f"clean Joomla Update run at {s.started}" if s.complete_line else "update running…")

    def step_post_cache(self):
        Fixer(self.remote(), self.site, apply=True, log=self.log.debug).clear_cache()
        return "cache/tmp cleared"

    def step_heal_post(self):
        if self.stage == "3.10":
            raise Skip("post-upgrade heals are for Joomla 4+")
        if not ({"template-compat", "no-passwordless"} & self.heal):
            raise Skip("no post-upgrade heals in JMIG_AUTO_HEAL")
        notes = []
        if "no-passwordless" in self.heal:
            Fixer(self.remote(), self.site, apply=True, log=self.log.info).disable_passwordless()
            notes.append("passwordless login off")
        if "template-compat" in self.heal:
            res = Fixer(self.remote(), self.site, apply=True, log=self.log.info).template_compat()
            if res.get("rolled_back"):
                raise NeedsAttention(f"template-compat changes broke the home page and were rolled back; "
                                     f"run `pipenv run jmig {self.site.name} diagnose`")
            if res["review"]:
                self.log.warning(f"{res['review']} template code issue(s) need a manual look (REVIEW lines above)")
            notes.append(f"{res['fixed']} code fix(es), {res['review']} to review")
        return "; ".join(notes)

    def _diagnose(self, post: dict) -> list[dict]:
        """Debug-mode stack traces for the failing pages (dev sites only)."""
        if is_prod(self.site):
            return []
        from .diagnose import diagnose
        bad = [u for u, p in post["pages"].items() if p.get("status", 0) >= 500 or p.get("errors")]
        if not bad:
            return []
        res = diagnose(self.remote(), self.site, bad[:3], log=self.log.info)
        out = self.dir / "diagnose.txt"
        lines = []
        for d in res:
            lines += [f"{d['url']}  HTTP {d['status']}", f"  error: {d['message']}"]
            lines += [f"  suspect: {s}" for s in d.get("suspects", [])]
            lines += [f"  frame:   {f}" for f in d["frames"][:8]] + [""]
        out.write_text("\n".join(lines))
        for line in lines:
            if line.strip():
                self.log.warning(f"    {line.strip()}")
        self.artifact("diagnose", out)
        return res

    def _schema_check(self) -> tuple[bool, str]:
        r = self.remote()
        rows = r.query("SELECT s.version_id FROM #__schemas s JOIN #__extensions e ON e.extension_id = s.extension_id "
                       "WHERE e.element = 'joomla' AND e.type = 'file'")  # files_joomla (id 700) holds the core schema
        db_ver = rows[0]["version_id"] if rows else None
        files = [a.filename[:-4] for a in r.listdir("administrator/components/com_admin/sql/updates/mysql")
                 if a.filename.endswith(".sql")]
        key = lambda v: [int(x) if x.isdigit() else x for x in re.split(r"[.-]", v)]  # noqa: E731
        latest = max(files, key=key) if files else None
        return (db_ver == latest and db_ver is not None), f"schema {db_ver} vs latest {latest}"

    def step_db_fix(self):
        return self.wait_for(
            "Database Fix in the admin",
            [f"Open {self.site.url}/administrator/index.php?option=com_installer&view=database",
             "Click 'Fix' (and 'Update Structure' if offered).",
             "jmig re-checks the schema version automatically."],
            check=self._schema_check, interval=20, timeout=3600)

    def step_audit_post(self):
        au = self._audit(f"post-{self.stage}")
        self.post_audit = au
        notes = []
        if self.stage == "4.4":
            self.log.info("    reminder: install Akeeba Backup 9+ (com_akeebabackup) and import the old profiles; "
                          "enable the Web Services API plugins + token for --via api.")
            notes.append("Akeeba 9 + API reminders logged")
        c = au.summary()
        return f"{c.get('BLOCKER', 0)} blockers, {c.get('WARN', 0)} warnings" + (f"; {'; '.join(notes)}" if notes else "")

    def step_online(self):
        if not self._offline_wanted():
            raise Skip("site wasn't taken offline")
        return self._set_offline(False)

    def step_snapshot_post(self):
        snap = self._snapshot(f"post-{self.stage}")
        errs = sum(1 for p in snap["pages"].values() if p.get("errors"))
        return (f"{len(snap['pages'])} pages, {errs} with errors, {len(snap['broken_images'])} broken images, "
                f"{len(snap.get('broken_assets', {}))} broken CSS/JS")

    @staticmethod
    def _count_regressions(lines: list[str]) -> int:
        n = 0
        for line in lines:
            m = re.match(r"## (.+) \((\d+)\)$", line.strip())  # section headers start with a newline
            if m and not m.group(1).startswith("New pages") and "Title changes" not in m.group(1):
                n += int(m.group(2))
        return n

    def step_compare(self):
        pre = S.load(self.site, f"pre-{self.stage}")
        post = S.load(self.site, f"post-{self.stage}")
        lines = S.compare(pre, post)
        out = self.dir / "compare.txt"
        out.write_text("\n".join(lines))
        n = self._count_regressions(lines)
        if n:
            self._diagnose(post)
        self.state["regressions"] = n
        self.artifact("compare", out)
        for line in lines[:40]:
            self.log.debug(line)
        if n:
            self.log.warning(f"{n} regressions: review {out}")
        return f"{n} regressions ({out.name})"

    def step_summary(self):
        st = self.state
        vis = st.get("visual") or {}
        lines = [f"# jmig run: {self.site.name} → Joomla {self.stage}", "",
                 f"- Started from: Joomla {st.get('start_version')}", f"- Now: {st.get('upgraded_version', '?')}",
                 f"- Regressions: {st.get('regressions', 0)}",
                 f"- Page check: PROBLEM {vis.get('PROBLEM', '-')}, REVIEW {vis.get('REVIEW', '-')}, OK {vis.get('OK', '-')}"
                 + (f" ([report]({st['artifacts']['visual_report']}))" if st.get("artifacts", {}).get("visual_report") else ""),
                 "", "| Step | Status | Note |", "| --- | --- | --- |"]
        for name in STEPS:
            s = st["steps"].get(name, {})
            note = str(s.get("note", "")).replace("|", "\\|").replace("\n", " ")[:160]
            status = "ok" if name == "summary" else s.get("status", "-")
            lines.append(f"| {name} | {status} | {note} |")
        shots = {k: v for k, v in st.get("artifacts", {}).items() if k.startswith("screenshot_")}
        if shots:
            lines += ["", "## Screenshots (before / after)", ""] + [f"- ![{k[11:]}]({v})" for k, v in sorted(shots.items())]
        lines += ["", "## Artifacts", ""] + [f"- {k}: {v}" for k, v in st.get("artifacts", {}).items()
                                              if not k.startswith("screenshot_")]
        nxt = stage_for(st.get("upgraded_version", "").replace("Joomla ", "") or "0.0")
        lines += ["", "## Next", "",
                  (f"- Review the compare report, then run the next stage: `pipenv run jmig {self.site.name} run`"
                   if nxt else "- Final version reached: enable automated core updates.")]
        if self.site.name.endswith("-dev"):
            lines.append(f"- Then repeat this stage on prod: `pipenv run jmig {self.site.name[:-4]}-prod run`")
        path = self.dir / "summary.md"
        path.write_text("\n".join(lines) + "\n")
        self.artifact("summary", path)
        if nxt is None:
            self.state["final"] = True
        notify(self.site, f"jmig {self.site.name}", f"Stage {self.stage} complete ({st.get('regressions', 0)} regressions)")
        return str(path)
