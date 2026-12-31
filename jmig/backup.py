"""Logical MySQL dump (no mysqldump needed). Works with every JMIG_DB_VIA route.

This adds to Akeeba backups (which cover files plus DB); it doesn't replace them.
Output: reports/<site>/backups/db-<label>-<ts>.sql.gz
"""
from __future__ import annotations

import gzip
from pathlib import Path

from pymysql.converters import escape_item

from .config import Site, timestamp
from .remote import Remote

BATCH = 250


def _lit(v) -> str:
    return escape_item(v, "utf8mb4")


def dump(remote: Remote, site: Site, label: str = "manual", all_tables: bool = False,
         progress=print) -> Path:
    prefix = remote.prefix
    tables = [next(iter(r.values())) for r in remote.query("SHOW FULL TABLES WHERE Table_type = 'BASE TABLE'")]
    if not all_tables:
        tables = [t for t in tables if t.startswith(prefix)]
    if not tables:
        raise RuntimeError(f"no tables with the prefix '{prefix}' in this database: nothing to back up. "
                           "Check JMIG_DB_PREFIX / JMIG_DB_NAME against the site's configuration.php.")
    out = site.subdir("backups") / f"db-{label}-{timestamp()}.sql.gz"
    with gzip.open(out, "wt", encoding="utf-8") as fh:
        fh.write("-- jmig dump\nSET NAMES utf8mb4;\nSET FOREIGN_KEY_CHECKS=0;\nSET SQL_MODE='NO_AUTO_VALUE_ON_ZERO';\n\n")
        for t in tables:
            create = remote.query(f"SHOW CREATE TABLE `{t}`")[0]["Create Table"]
            fh.write(f"DROP TABLE IF EXISTS `{t}`;\n{create};\n")
            n = 0
            for cols, rows in remote.iter_rows(t, BATCH):
                if not rows:
                    continue
                collist = ", ".join(f"`{c}`" for c in cols)
                fh.write(f"INSERT INTO `{t}` ({collist}) VALUES\n"
                         + ",\n".join("(" + ", ".join(_lit(v) for v in row) + ")" for row in rows) + ";\n")
                n += len(rows)
            fh.write("\n")
            progress(f"  {t}: {n} rows")
        fh.write("SET FOREIGN_KEY_CHECKS=1;\n")
    out.chmod(0o600)
    return out
