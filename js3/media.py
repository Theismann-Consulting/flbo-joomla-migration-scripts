"""Move the site's uploaded files to S3 and point the content at them.

"Uploaded files" means everything that isn't part of Joomla, its extensions or the template: images/ plus
any other top-level folder of the site (files/, newsletters/, pdf/, video/…). JS3_MEDIA_SOURCES=auto finds
them; Joomla's own folders (templates/, media/, administrator/…), nested Joomla sites and folders holding PHP
are never included.

sync     copy every file of those folders to s3://<bucket>/<JS3_MEDIA_DIRECTORY>/<folder>/… (resumable; each
         object checked by size and an MD5 kept in its metadata). The local files stay.
         Manifest: reports/<site>/js3/media-manifest.json
rewrite  in the site's tables (not the template's settings), replace references to synced files (images/x.jpg,
         /files/x.pdf, https://<site>/images/x.jpg, JSON-escaped forms, joomlaImage://local-images/…) with the
         public S3 URL. Dry run by default; --apply writes, with a jmig undo record.
verify   every rewritten URL answers 200, no references to synced files are left, and the site's pages
         still load (jmig's crawl).

The rewrite is a direct database write: Joomla has no API that edits references across all tables.
"""
from __future__ import annotations

import hashlib
import html
import json
import mimetypes
import re
import stat
from pathlib import Path
from typing import Iterable
from urllib.parse import quote, unquote, urlparse

import requests
from boto3.s3.transfer import TransferConfig
from botocore.exceptions import ClientError

from jmig.config import Site, timestamp
from jmig.remote import Remote

from . import bucket as B
from . import settings as S

# Never uploaded: server code and server config, even inside an uploads folder
SKIP_NAMES = {"index.html", ".htaccess", "web.config", ".DS_Store", "Thumbs.db", ".user.ini", "php.ini"}
CODE_EXT = (".php", ".phtml", ".phar", ".php3", ".php4", ".php5", ".php7", ".phps", ".cgi", ".pl", ".py", ".sh")
# Top-level folders that belong to Joomla, its extensions, the template or the host: never media sources
NOT_MEDIA = {"administrator", "api", "bin", "cache", "cli", "components", "includes", "installation", "language",
             "layouts", "libraries", "logs", "log", "media", "modules", "plugins", "templates", "tmp", "temp",
             "cgi-bin", "vendor", "node_modules", "stats", "webstat", "awstats", "error_docs", "logs_old"}
# Tables never rewritten (name after the prefix): logs, caches, indexes, history, and the template's settings
EXCLUDE_TABLES = {"session", "action_logs", "action_log_config", "action_logs_extensions", "action_logs_users",
                  "ucm_history", "history", "redirect_links", "updates", "update_sites", "update_sites_extensions",
                  "schemas", "user_keys", "mail_templates", "messages", "privacy_consents", "privacy_requests",
                  "scheduler_logs", "webauthn_credentials", "user_mfa",
                  # templates and their settings are left alone: only uploaded files and content move
                  "template_styles", "template_overrides"}
EXCLUDE_TABLE_PREFIXES = ("finder_", "akeebabackup_", "ak_", "admintools_")
TEXT_TYPES = ("char", "varchar", "tinytext", "text", "mediumtext", "longtext")
MULTIPART = TransferConfig(multipart_threshold=64 * 1024 * 1024, multipart_chunksize=32 * 1024 * 1024)


def manifest_path(site: Site) -> Path:
    return site.subdir("js3") / "media-manifest.json"


def load_manifest(site: Site) -> dict:
    p = manifest_path(site)
    return json.loads(p.read_text()) if p.exists() else {"files": {}}


def _save_manifest(site: Site, man: dict) -> None:
    p = manifest_path(site)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(man, indent=1, sort_keys=True))
    tmp.replace(p)


def s3_key(directory: str, rel: str) -> str:
    return f"{directory}/{rel}" if directory else rel


def public_url(base: str, rel: str) -> str:
    return f"{base}/{quote(rel, safe='/~!$&()*+,;=:@-._')}"


def media_file(name: str) -> bool:
    low = name.lower()
    return name not in SKIP_NAMES and not name.startswith(".") and not low.endswith(CODE_EXT)


# ── which folders hold uploads ─────────────────────────────────────────────
MAX_CODE_FILES = 10  # a document library may have a few PHP pages listing it; more than this is an application


def discover_sources(remote: Remote, setting: str) -> tuple[list[str], dict[str, str], dict[str, list[str]]]:
    """(source folders, {skipped folder: reason}, {source: its code files, which stay on the server}).
    `setting` is JS3_MEDIA_SOURCES: 'auto' or a comma-separated list of folders."""
    if setting.strip().lower() != "auto":
        return [s.strip().strip("/") for s in setting.split(",") if s.strip()], {}, {}
    sources, skipped, code = [], {}, {}
    for a in sorted(remote.listdir(""), key=lambda x: x.filename):
        name = a.filename
        if not stat.S_ISDIR(a.st_mode or 0) or name.startswith("."):
            continue
        if name.lower() in NOT_MEDIA and name != "images":
            continue
        if "backup" in name.lower():
            skipped[name] = "looks like backups, not uploads"
            continue
        if remote.exists(f"{name}/configuration.php") or remote.exists(f"{name}/wp-config.php"):
            skipped[name] = "another website lives here"
            continue
        scripts = [p for p, at in remote.walk(name, maxdepth=8, max_entries=50_000)
                   if not stat.S_ISDIR(at.st_mode or 0) and p.lower().endswith(CODE_EXT)]
        if len(scripts) > MAX_CODE_FILES:
            skipped[name] = f"{len(scripts)} code files: an application, not uploads"
            continue
        sources.append(name)
        if scripts:
            code[name] = sorted(scripts)
    return sources, skipped, code


def local_files(remote: Remote, sources: list[str]) -> dict[str, tuple[int, int]]:
    """{path relative to the web root: (size, mtime)} for every uploaded file in the source folders."""
    out = {}
    for source in sources:
        for rel, a in remote.walk(source):
            if stat.S_ISDIR(a.st_mode or 0):
                continue
            if not media_file(a.filename) or any(part.startswith(".") for part in rel.split("/")):
                continue
            out[rel] = (a.st_size or 0, int(a.st_mtime or 0))
    return out


# ── sync ───────────────────────────────────────────────────────────────────
def _stream_md5(path: Path) -> str:
    h = hashlib.md5()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def sync(remote: Remote, site: Site, apply: bool, log=print) -> dict:
    m = S.media(site)
    base = S.media_url(site)
    sources, skipped, code = discover_sources(remote, m["sources"])
    log(f"upload folders: {', '.join(f'{s}/' for s in sources) or 'none'}"
        + (" (JS3_MEDIA_SOURCES=auto)" if m["sources"] == "auto" else ""))
    for name, why in skipped.items():
        log(f"  not included: {name}/ ({why}); add it to JS3_MEDIA_SOURCES if it does hold uploads")
    for name, scripts in code.items():
        log(f"  {name}/ has page code ({', '.join(s.split('/')[-1] for s in scripts[:4])}"
            f"{'…' if len(scripts) > 4 else ''}): it is never copied or changed, and it keeps listing the local copies")
    if not sources:
        raise SystemExit("No upload folders found on the server.")
    s3 = B.client(site, "MEDIA")
    acl = B.media_acl(site, s3)
    man = load_manifest(site)
    man.update(bucket=m["bucket"], directory=m["directory"], url=base,
               sources=sorted(set(man.get("sources", [])) | set(sources)))
    files = local_files(remote, sources)
    if m["max_mb"]:
        big = {r: sm for r, sm in files.items() if sm[0] > m["max_mb"] * 1e6}
        for r, (size, _) in sorted(big.items()):
            log(f"  stays local: {r} ({size / 1e6:.0f} MB > JS3_MEDIA_MAX_MB={m['max_mb']:g})")
        files = {r: sm for r, sm in files.items() if r not in big}
    todo = {r: sm for r, sm in files.items()
            if (man["files"].get(r) or {}).get("size") != sm[0] or (man["files"].get(r) or {}).get("mtime") != sm[1]}
    total = sum(s for s, _ in todo.values())
    tag = "APPLY " if apply else "DRYRUN"
    by_ext: dict[str, int] = {}
    for r in files:
        ext = Path(r).suffix.lower() or "(none)"
        by_ext[ext] = by_ext.get(ext, 0) + 1
    log(f"{tag} {len(files)} files ({', '.join(f'{n} {e}' for e, n in sorted(by_ext.items(), key=lambda x: -x[1])[:8])}); "
        f"{len(todo)} to copy ({total / 1e6:.1f} MB) → s3://{m['bucket']}/{m['directory']}/ "
        f"(ACL {acl}, Cache-Control '{m['cache_control']}')")
    gone = sorted(r for r in set(man["files"]) - set(files) if r.split("/")[0] in sources)
    if gone:
        log(f"note: {len(gone)} synced file(s) no longer exist on the server (kept in S3 and in the manifest)")
    if not apply:
        return {"sources": sources, "files": len(files), "todo": len(todo), "bytes": total}
    B.require_safe(site, "MEDIA", log)
    spool = site.subdir("js3") / "spool"
    spool.mkdir(exist_ok=True)
    done = 0
    for i, (rel, (size, mtime)) in enumerate(sorted(todo.items()), 1):
        local = spool / "current"
        try:
            remote.sftp.get(remote.path(rel), str(local))
        except (IOError, OSError) as e:
            log(f"  skip {rel}: can't read it over SFTP ({e})")
            continue
        if local.stat().st_size != size:
            log(f"  skip {rel}: changed while copying (run media-sync again)")
            continue
        md5 = _stream_md5(local)
        key = s3_key(m["directory"], rel)
        try:
            head = s3.head_object(Bucket=m["bucket"], Key=key)
            same = head["ContentLength"] == size and head.get("Metadata", {}).get("md5") == md5
        except ClientError:
            same = False
        if not same:
            extra = {"ContentType": mimetypes.guess_type(rel)[0] or "application/octet-stream",
                     "CacheControl": m["cache_control"], "Metadata": {"md5": md5}}
            if acl == "public-read":
                extra["ACL"] = "public-read"
            s3.upload_file(str(local), m["bucket"], key, ExtraArgs=extra, Config=MULTIPART)
            head = s3.head_object(Bucket=m["bucket"], Key=key)
            if head["ContentLength"] != size or head.get("Metadata", {}).get("md5") != md5:
                raise SystemExit(f"S3 has {key} with {head['ContentLength']} bytes, expected {size}: stopping")
        man["files"][rel] = {"size": size, "mtime": mtime, "md5": md5, "key": key, "synced": timestamp()}
        done += 1
        if i % 25 == 0 or i == len(todo):
            _save_manifest(site, man)
            log(f"  {i}/{len(todo)} copied")
    (spool / "current").unlink(missing_ok=True)
    _save_manifest(site, man)
    log(f"{done} files copied; manifest {manifest_path(site)}")
    return {"sources": sources, "files": len(files), "copied": done}


# ── reference rewriting (pure, unit-tested) ─────────────────────────────────
class Rewriter:
    """Rewrites references to synced files in a text value. `files` are paths relative to the web root
    (images/a.jpg, files/b.pdf); only those are touched. The separator style (/ or JSON's \\/) is kept."""

    def __init__(self, sources: Iterable[str], files: Iterable[str], base_url: str, site_hosts: Iterable[str],
                 adapter_to: str = "js3-s3", base_path: str = ""):
        self.files = set(files)
        self.base = base_url.rstrip("/")
        self.adapter_to = adapter_to
        hosts = "|".join(re.escape(h) for h in sorted(set(site_hosts), key=len, reverse=True)) or "(?!)"
        sl = r"(?:\\?/)"
        srcs = "|".join(re.escape(s).replace("/", sl) for s in sorted(set(sources), key=len, reverse=True)) or "(?!)"
        seg = r"[^\"'<>()#?\\/\r\n\t|,]+"
        bp = "".join(re.escape(part) + sl for part in base_path.strip("/").split("/") if part)
        # optional site origin or root slash (plus the site's subfolder, if any), then <folder>/, then the path
        # (spaces allowed inside segments: Joomla 3 accepted file names with spaces)
        self.rx = re.compile(
            r"(?<![\w.\\/-])"
            rf"(?P<pre>https?:{sl}{sl}(?:{hosts})(?::\d+)?{sl}{bp}|{sl}{bp})?"
            rf"(?P<src>{srcs})(?P<sep>{sl})(?P<path>{seg}(?:{sl}{seg})*)")
        # Joomla 4+ media fields: #joomlaImage://local-<folder>/<path> (the local adapter of that folder)
        self.rx_adapter = re.compile(
            rf"(?P<head>joomlaImage:{sl}{sl})local-(?P<src>{srcs})(?P<sep>{sl})(?P<path>{seg}(?:{sl}{seg})*)")

    def _match_file(self, src: str, raw_path: str) -> tuple[str, str] | None:
        """(file, raw text it came from) for the longest prefix of raw_path (cut at the end or before a space)
        that names a synced file in folder src."""
        src = src.replace("\\/", "/")
        norm = raw_path.replace("\\/", "/")
        cuts = sorted({len(norm)} | {i for i, ch in enumerate(norm) if ch == " "}, reverse=True)
        for cut in cuts:
            cand = norm[:cut].rstrip()
            for form in (cand, html.unescape(cand), unquote(cand), unquote(html.unescape(cand))):
                if f"{src}/{form}" in self.files:
                    raw_len = len(cand.replace("/", "\\/")) if "\\/" in raw_path else len(cand)
                    return f"{src}/{form}", raw_path[:raw_len]
        return None

    def rewrite(self, text: str) -> tuple[str, list[tuple[str, str]]]:
        hits: list[tuple[str, str]] = []
        if not text:
            return text, hits

        def ref(mt: re.Match) -> str:
            path = mt.group("path")
            found = self._match_file(mt.group("src"), path)
            if not found:
                # a space may separate two references that the path pattern ran together
                cut = path.find(" ")
                if cut < 0:
                    return mt.group(0)
                return mt.group(0)[:len(mt.group(0)) - len(path) + cut] + self.rx.sub(ref, path[cut:])
            rel, raw = found
            url = public_url(self.base, rel)
            if "\\/" in mt.group("sep"):
                url = url.replace("/", "\\/")
            old = (mt.group("pre") or "") + mt.group("src") + mt.group("sep") + raw
            hits.append((old.replace("\\/", "/"), public_url(self.base, rel)))
            return url + self.rx.sub(ref, path[len(raw):])

        def adapter(mt: re.Match) -> str:
            if not self._match_file(mt.group("src"), mt.group("path")):
                return mt.group(0)
            # the S3 connection's root holds every folder, so the folder becomes part of the path
            return (mt.group("head") + self.adapter_to + mt.group("sep") + mt.group("src") + mt.group("sep")
                    + mt.group("path"))

        new = self.rx.sub(ref, text)
        new = self.rx_adapter.sub(adapter, new)
        return new, hits


def site_base_path(site: Site) -> str:
    return urlparse(site.url).path.strip("/")


def site_hosts(site: Site) -> list[str]:
    host = urlparse(site.url).netloc
    bare = host[4:] if host.startswith("www.") else host
    return [host, bare, f"www.{bare}"]


def rewriter_for(site: Site, man: dict) -> Rewriter:
    files = {rel for rel, info in man.get("files", {}).items() if info.get("md5")}
    return Rewriter(man.get("sources", []), files, man["url"], site_hosts(site), S.adapter_id(site),
                    site_base_path(site))


def _tables(remote: Remote, extra_exclude: list[str]) -> list[str]:
    pfx = remote.prefix
    names = [next(iter(r.values())) for r in remote.query("SHOW FULL TABLES WHERE Table_type = 'BASE TABLE'")]
    out = []
    for t in names:
        if not t.startswith(pfx):
            continue
        short = t[len(pfx):]
        if short in EXCLUDE_TABLES or short.startswith(EXCLUDE_TABLE_PREFIXES) or short in extra_exclude:
            continue
        out.append(t)
    return out


def _columns(remote: Remote, tables: list[str]) -> dict[str, dict]:
    """{table: {'pk': col or None, 'cols': [text columns]}}"""
    info = {t: {"pk": None, "cols": [], "pks": []} for t in tables}
    for r in remote.query("SELECT TABLE_NAME, COLUMN_NAME, DATA_TYPE, COLUMN_KEY FROM information_schema.COLUMNS "
                          "WHERE TABLE_SCHEMA = DATABASE() ORDER BY TABLE_NAME, ORDINAL_POSITION"):
        t = r["TABLE_NAME"]
        if t not in info:
            continue
        if r["COLUMN_KEY"] == "PRI":
            info[t]["pks"].append(r["COLUMN_NAME"])
        if r["DATA_TYPE"].lower() in TEXT_TYPES:
            info[t]["cols"].append(r["COLUMN_NAME"])
    for t, v in info.items():
        v["pk"] = v["pks"][0] if len(v["pks"]) == 1 else None
    return info


def _like(s: str) -> str:
    return "%" + s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def scan(remote: Remote, site: Site, rw: Rewriter, sources: list[str], progress=None):
    """Yield (table, pk, id, col, old, new, hits) for every value the rewriter would change.
    Also yields (table, None, None, None, None, None, reason) for tables it has to skip."""
    m = S.media(site)
    tables = _tables(remote, m["exclude_tables"])
    cols = _columns(remote, tables)
    needles = tuple(_like(s) for s in sources)
    for t in tables:
        c = cols[t]
        if not c["cols"]:
            continue
        if progress:
            progress(f"  scanning {t}")
        if not c["pk"]:
            cond = " OR ".join(f"`{col}` LIKE %s" for col in c["cols"] for _ in needles)
            if remote.query(f"SELECT 1 FROM `{t}` WHERE {cond} LIMIT 1", needles * len(c["cols"])):
                yield t, None, None, None, None, None, "no single-column primary key: review this table by hand"
            continue
        pk = c["pk"]
        for col in c["cols"]:
            if col == pk:
                continue
            cond = "(" + " OR ".join(f"`{col}` LIKE %s" for _ in needles) + ")"
            last = None
            while True:
                where = cond + (f" AND `{pk}` > %s" if last is not None else "")
                args = needles + ((last,) if last is not None else ())
                rows = remote.query(f"SELECT `{pk}` AS id, `{col}` AS val FROM `{t}` WHERE {where} "
                                    f"ORDER BY `{pk}` LIMIT 200", args)
                for r in rows:
                    new, hits = rw.rewrite(r["val"])
                    if new != r["val"]:
                        yield t, pk, r["id"], col, r["val"], new, hits
                if len(rows) < 200:
                    break
                last = rows[-1]["id"]


def rewrite(remote: Remote, site: Site, apply: bool, log=print) -> Path | None:
    man = load_manifest(site)
    if not man["files"]:
        raise SystemExit("Nothing has been copied to S3 yet: run `js3 <site> media-sync --apply` first.")
    if man.get("url") != S.media_url(site):
        raise SystemExit("JS3_MEDIA_URL changed since the last media-sync: run media-sync again.")
    rw = rewriter_for(site, man)
    if apply:
        B.require_safe(site, "MEDIA", log)  # content will load these files from CloudFront
    tag = "APPLY " if apply else "DRYRUN"
    report = site.subdir("js3") / f"rewrite-{timestamp()}.json"
    ops, rows, skipped, refs = [], [], [], {}
    for t, pk, ident, col, old, new, hits in scan(remote, site, rw, man["sources"], progress=log):
        if pk is None:
            skipped.append((t, hits))
            log(f"  WARN  {t}: {hits}")
            continue
        for o, u in hits:
            refs[o] = u
        log(f"{tag} {t}.{col} [{pk}={ident}]: {len(hits)} reference(s)" if hits else
            f"{tag} {t}.{col} [{pk}={ident}]: Media Manager reference(s)")
        rows.append({"table": t, "key": pk, "id": ident, "col": col, "refs": hits})
        if apply:
            n = remote.execute(f"UPDATE `{t}` SET `{col}` = %s WHERE `{pk}` = %s AND `{col}` = %s", (new, ident, old),
                               replace=False)
            if n != 1:
                log(f"  {t}.{col} [{pk}={ident}] changed while scanning; left as is (run rewrite again)")
                continue
            ops.append({"op": "update", "table": t, "key": pk, "id": ident, "col": col, "old": old})
    if apply:
        remote.end_writes()
    report.write_text(json.dumps({"applied": apply, "rows": rows, "skipped_tables": skipped,
                                  "urls": sorted(set(refs.values()))}, indent=1, default=str))
    log(f"{len(rows)} value(s) in {len({r['table'] for r in rows})} table(s), {len(refs)} distinct reference(s) "
        f"{'rewritten' if apply else 'would be rewritten'}; report {report}")
    if not (apply and ops):
        return None
    undo = site.subdir("changes") / f"{timestamp()}-js3-media-rewrite.json"
    undo.write_text(json.dumps({"site": site.name, "fix": "js3-media-rewrite", "ops": ops}, indent=1, default=str))
    log(f"Undo record: {undo}  (pipenv run jmig {site.name} restore {undo} --apply)")
    try:
        from jmig.fixes import Fixer
        Fixer(remote, site, apply=True, log=lambda s: None).clear_cache()
        log("Joomla cache cleared")
    except Exception as exc:  # cache clearing is a courtesy
        log(f"note: could not clear Joomla's cache ({exc}); run: pipenv run jmig {site.name} fix clear-cache --apply")
    return undo


# ── verify ─────────────────────────────────────────────────────────────────
def verify(remote: Remote, site: Site, max_pages: int = 200, log=print) -> int:
    """Returns the number of problems found."""
    man = load_manifest(site)
    problems = 0
    urls = []
    for p in sorted(site.subdir("js3").glob("rewrite-*.json")):
        d = json.loads(p.read_text())
        if d.get("applied"):
            urls += d.get("urls", [])
    urls = sorted(set(urls))
    log(f"checking {len(urls)} rewritten URL(s)…")
    s = requests.Session()
    s.headers.update({"User-Agent": "js3/1.0", "Referer": site.url + "/"})  # as the site's own pages load them
    for u in urls:
        try:
            st = s.head(u, timeout=20, allow_redirects=True).status_code
        except requests.RequestException:
            st = 0
        if st != 200:
            problems += 1
            log(f"  PROBLEM {u}: HTTP {st}")
    if man.get("files"):
        left = 0
        for t, pk, ident, col, _old, _new, _hits in scan(remote, site, rewriter_for(site, man), man["sources"]):
            if pk is not None:
                left += 1
                if left <= 20:
                    log(f"  LEFT    {t}.{col} [{pk}={ident}] still points at local copies")
        problems += left
        log(f"{left} value(s) still reference local copies of synced files")
    from jmig import snapshot
    log(f"crawling {site.url} (up to {max_pages} pages)…")
    snap = snapshot.crawl(site, max_pages=max_pages, check_images=True)
    bad_pages = [u for u, p in snap["pages"].items() if p.get("status", 0) >= 400 or p.get("status") == 0]
    for u in bad_pages[:20]:
        log(f"  PROBLEM page {u}: HTTP {snap['pages'][u].get('status')}")
    for u, info in list(snap["broken_images"].items())[:20]:
        log(f"  PROBLEM image {u}: HTTP {info['status']} (on {', '.join(info['pages'][:2])})")
    problems += len(bad_pages) + len(snap["broken_images"])
    log(f"{len(snap['pages'])} pages crawled; {problems} problem(s) in total")
    return problems
