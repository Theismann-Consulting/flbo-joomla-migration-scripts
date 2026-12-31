"""Joomla core schema updates: read Joomla Update's log, and resume an update that stopped partway.

When a Joomla Update hits an SQL error (e.g. "Duplicate entry … for key …PRIMARY" because a row
already exists), Joomla stops running the remaining update files but still finishes the file copy.
The site then runs new code on a half-updated database. `resume()` continues exactly where Joomla
stopped:

* it reads administrator/logs/joomla_update.php to find the last session, the failed file and how
  many of its statements succeeded (Joomla runs them in order and stops at the first failure)
* it runs the remaining statements of that file and all later files, in Joomla's order
* "already there" outcomes count as done: duplicate key on INSERT, duplicate column/index, table
  exists, can't drop missing; statements marked /** CAN FAIL **/ are tolerated like Joomla does
* any other error stops with the exact file + statement; progress is saved in #__schemas after
  each file, so it can be resumed again
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

UPDATES_DIR = "administrator/components/com_admin/sql/updates/mysql"
LOG = "administrator/logs/joomla_update.php"
ALREADY_DONE = {1050: "table exists", 1060: "column exists", 1061: "index exists", 1062: "row exists",
                1091: "already dropped", 1146: "table already gone"}


def vkey(v: str) -> list:
    return [int(x) if x.isdigit() else x for x in re.split(r"[.-]", v)]


def split_sql(sql: str) -> list[str]:
    """Split an SQL file into statements (quotes, backticks and comments aware), like Joomla's splitSql."""
    out, buf, i, n = [], [], 0, len(sql)
    quote = None
    while i < n:
        c = sql[i]
        if quote:
            buf.append(c)
            if c == "\\" and quote != "`" and i + 1 < n:
                buf.append(sql[i + 1])
                i += 2
                continue
            if c == quote:
                quote = None
        elif c in ("'", '"', "`"):
            quote = c
            buf.append(c)
        elif sql.startswith("/*", i):
            j = sql.find("*/", i + 2)
            j = n if j < 0 else j + 2
            buf.append(sql[i:j])
            i = j
            continue
        elif sql.startswith("--", i) or (c == "#" and not sql.startswith("#__", i)):  # `#__table` is a prefix, not a comment
            j = sql.find("\n", i)
            i = n if j < 0 else j
            continue
        elif c == ";":
            stmt = "".join(buf).strip()
            if stmt and re.sub(r"/\*.*?\*/", "", stmt, flags=re.S).strip():
                out.append(stmt)
            buf = []
        else:
            buf.append(c)
        i += 1
    tail = "".join(buf).strip()
    if tail and re.sub(r"/\*.*?\*/", "", tail, flags=re.S).strip():
        out.append(tail)
    return out


def replace_prefix(sql: str, prefix: str) -> str:
    """#__ → prefix outside quoted strings (as Joomla's replacePrefix does)."""
    out, quote, i = [], None, 0
    while i < len(sql):
        c = sql[i]
        if quote:
            out.append(c)
            if c == "\\" and i + 1 < len(sql):
                out.append(sql[i + 1])
                i += 2
                continue
            if c == quote:
                quote = None
        elif c in ("'", '"'):
            quote = c
            out.append(c)
        elif sql.startswith("#__", i):
            out.append(prefix)
            i += 3
            continue
        else:
            out.append(c)
        i += 1
    return "".join(out)


@dataclass
class Session:
    started: str = ""
    old_version: str = ""
    new_version: str = ""
    incomplete: bool = False
    errors: list = field(default_factory=list)
    ran: dict = field(default_factory=dict)  # file → statements that succeeded
    last_file: str = ""
    complete_line: bool = False
    finalising: bool = False  # Joomla reached its "Finalising installation" step (database updates come after it)
    last_time: str = ""       # timestamp of the session's latest log line


def update_log_lines(remote) -> list[str]:
    """joomla_update.php plus its rotated copies (N.joomla_update.php, from Joomla 5's "Rotate Logs" task),
    oldest first."""
    import posixpath
    logdir, name = posixpath.split(LOG)
    rotated = []
    for a in remote.listdir(logdir):
        m = re.fullmatch(r"(\d+)\." + re.escape(name), a.filename)
        if m:
            rotated.append((int(m.group(1)), a.filename))
    lines = []
    for _, fn in sorted(rotated, reverse=True):  # highest number = oldest
        lines += (remote.read_text(f"{logdir}/{fn}") or "").splitlines()
    lines += (remote.read_text(LOG) or "").splitlines()
    return lines


def last_session(remote) -> Session | None:
    return parse_session(update_log_lines(remote))


def parse_session(lines: list[str]) -> Session | None:
    """The last Joomla Update run in the log. A run starts at "Update started by" (Joomla 4+) or, when that
    line is missing (Joomla 3), at "Starting installation of new version"."""
    start, installing = None, False
    for i, l in enumerate(lines):
        if "Update started by" in l:
            start, installing = i, False
        elif "Starting installation of new version" in l:
            if start is None or installing:
                start = i
            installing = True
    if start is None:
        return None
    s = Session(started=lines[start].split("\t")[0])
    for line in lines[start:]:
        msg = line.split("\t")[-1]
        if line[:1].isdigit():
            s.last_time = line.split("\t")[0].split(" ")[0]
        if "Update started by" in msg:
            m = re.search(r"Old version is ([\d.]+)", msg)
            s.old_version = m.group(1) if m else ""
        if "Finalising installation" in msg:
            s.finalising = True
        m = re.match(r"Ran query from file ([\w.-]+)\.\s+Query text:", msg)
        if m:
            s.ran[m.group(1)] = s.ran.get(m.group(1), 0) + 1
            s.last_file = m.group(1)
        if "INCOMPLETE" in msg:
            s.incomplete = True
        if "\tERROR\t" in line or "Error SQL" in msg:
            s.errors.append(msg[:300])
        m = re.search(r"Update to version ([\d.]+) is complete", msg)
        if m:
            s.new_version, s.complete_line = m.group(1), True
    return s


def core_schema(remote) -> tuple[int | None, str | None]:
    rows = remote.query("SELECT s.extension_id, s.version_id FROM #__schemas s JOIN #__extensions e "
                        "ON e.extension_id = s.extension_id WHERE e.element = 'joomla' AND e.type = 'file'")
    return (int(rows[0]["extension_id"]), rows[0]["version_id"]) if rows else (None, None)


def pending_files(remote, current: str) -> list[str]:
    files = [a.filename[:-4] for a in remote.listdir(UPDATES_DIR) if a.filename.endswith(".sql")]
    return sorted((f for f in files if vkey(f) > vkey(current)), key=vkey)


def resume(remote, apply: bool, log=print) -> dict:
    """Continue an interrupted core schema update. Returns a summary dict."""
    eid, current = core_schema(remote)
    if not current:
        raise SystemExit("No core schema version recorded in #__schemas; run Joomla's Database Fix instead.")
    sess = last_session(remote)
    files = pending_files(remote, current)
    skip_first = 0
    if sess and sess.incomplete and sess.last_file:
        failed = sess.last_file
        if vkey(failed) <= vkey(current) and not (files and files[0] == failed):
            # Joomla's Database Fix moved the version past the failure without running the data updates
            log(f"the core schema says {current}, but the last Joomla Update ({sess.started}) stopped in {failed}; "
                f"the version was moved on without the remaining updates (Database Fix?). Resuming from {failed}.")
            every = [a.filename[:-4] for a in remote.listdir(UPDATES_DIR) if a.filename.endswith(".sql")]
            files = sorted((f for f in every if vkey(f) >= vkey(failed)), key=vkey)
        if files and files[0] == failed:
            # Joomla logs "Ran query …" before executing, so the failed file's last logged statement is the one
            # that failed: only the ones before it are done
            skip_first = max(0, sess.ran.get(failed, 0) - 1)
            log(f"last update (from {sess.old_version}) stopped in {failed} after {skip_first} statement(s): "
                f"{sess.errors[0] if sess.errors else ''}")
    if not files:
        log(f"core schema {current} is current; nothing to resume")
        return {"files": 0, "statements": 0, "skipped": 0, "current": current}
    max_ext = int(remote.scalar("SELECT COALESCE(MAX(extension_id), 0) FROM #__extensions") or 0)
    log(f"core schema {current}: {len(files)} update file(s) to run ({files[0]} … {files[-1]})")
    ran = skipped = 0
    for fi, name in enumerate(files):
        stmts = split_sql(remote.read_text(f"{UPDATES_DIR}/{name}.sql") or "")
        for si, stmt in enumerate(stmts):
            short = re.sub(r"\s+", " ", stmt)[:90]
            if fi == 0 and si < skip_first:
                log(f"  {name} #{si + 1}: already applied by Joomla ({short})")
                continue
            can_fail = "/** CAN FAIL **/" in stmt
            if not apply:
                log(f"  {name} #{si + 1}: would run: {short}")
                ran += 1
                continue
            try:
                remote.execute(replace_prefix(stmt, remote.prefix), replace=False)
                ran += 1
            except Exception as exc:
                errno = exc.args[0] if getattr(exc, "args", None) and isinstance(exc.args[0], int) else None
                is_insert = re.match(r"\s*(/\*.*?\*/\s*)*INSERT\b", stmt, re.S | re.I)
                if errno == 1062 and is_insert:
                    # some rows already exist: add the missing ones, keep the existing ones
                    remote.execute(replace_prefix(re.sub(r"\bINSERT\s+INTO\b", "INSERT IGNORE INTO", stmt, count=1,
                                                         flags=re.I), remote.prefix), replace=False)
                    skipped += 1
                    log(f"  {name} #{si + 1}: some rows already existed; added only the missing ones: {short}")
                    continue
                if errno in ALREADY_DONE and errno != 1062 or can_fail:
                    skipped += 1
                    log(f"  {name} #{si + 1}: {ALREADY_DONE.get(errno, 'allowed to fail')}, skipped: {short}")
                    continue
                raise RuntimeError(f"{name} statement #{si + 1} failed: {exc}\n    {short}") from exc
        if apply:
            remote.execute("UPDATE #__schemas SET version_id = %s WHERE extension_id = %s", (name, eid))
        log(f"  ✔ {name} ({len(stmts)} statement(s))" if apply else f"  · {name} ({len(stmts)} statement(s))")
    if apply:
        removed = dedupe_extensions(remote, max_ext, log)
        skipped += removed
        remote.end_writes()
    return {"files": len(files), "statements": ran, "skipped": skipped, "current": files[-1] if apply else current}


def dedupe_extensions(remote, max_id_before: int, log=print) -> int:
    """#__extensions has no unique key: if a replayed INSERT added a second row for an extension that already
    existed, delete the new row and keep the original (with its settings)."""
    dups = remote.query(
        "SELECT n.extension_id AS new_id, o.extension_id AS old_id, n.type, n.element, n.folder, n.client_id "
        "FROM #__extensions n JOIN #__extensions o ON o.type = n.type AND o.element = n.element "
        "AND o.folder = n.folder AND o.client_id = n.client_id AND o.extension_id <= %s "
        "WHERE n.extension_id > %s", (max_id_before, max_id_before))
    for d in dups:
        remote.execute("DELETE FROM #__extensions WHERE extension_id = %s", (d["new_id"],))
        log(f"  removed duplicate {d['type']} {d['folder']}/{d['element']} (new id {d['new_id']}; kept {d['old_id']})")
    return len(dups)
