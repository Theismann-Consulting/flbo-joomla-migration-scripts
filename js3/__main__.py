"""js3: Amazon S3 for Joomla sites. Akeeba backups go to S3, and so do the Media Manager and all uploaded files.

    pipenv run js3 <site> <command> [--apply]
    pipenv run js3 build-plugin               build joomla/plg_filesystem_js3 into reports/js3/*.zip

Same site files as jmig (sites/<site>.env, JS3_* keys; template: sites/site.env.example).
The S3 buckets, IAM users and CloudFront are set up elsewhere; js3 only configures the website.
Every command that changes something is a dry run unless --apply.

Commands (in the usual order)
  status                 what's configured now: Akeeba edition and profile, S3 plugin, media sync state
  check [--write-test]   read-only checks of both buckets with the site's keys (--write-test: put+delete one object)
  akeeba-pro             install Akeeba Backup Professional (Download ID in JS3_AKEEBA_DLID) over Core
  akeeba-s3              set the backup profile (JS3_AKEEBA_PROFILE) to upload every backup to S3
  akeeba-verify          latest backups and whether each one reached S3
  media-plugin           install plg_filesystem_js3 and add the S3 connection to the Media Manager
  media-sync             copy every uploaded file (images, PDFs, videos…; not the template) to S3; local files stay
  media-rewrite          point content at the S3 copies (database write, jmig undo record)
  media-verify           rewritten URLs answer, nothing local left, pages and images load
  setup                  check → akeeba-pro → akeeba-s3 → media-plugin → media-sync → media-rewrite
  restore <undo.json>    revert a js3 change (Akeeba profile, plugin settings, or the rewrite)
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from rich.console import Console
from rich.table import Table

from jmig.config import load_site

console = Console()
STYLE = {"BLOCKER": "bold red", "WARN": "yellow", "INFO": "cyan", "OK": "green"}
COMMANDS = ("status", "check", "akeeba-pro", "akeeba-s3", "akeeba-verify", "media-plugin", "media-sync",
            "media-rewrite", "media-verify", "setup", "restore")


def say(msg: str) -> None:
    console.print(msg, markup=False, highlight=False)


def parse(argv):
    p = argparse.ArgumentParser(prog="js3", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("site")
    p.add_argument("cmd", choices=COMMANDS)
    p.add_argument("file", nargs="?", help="undo record (restore)")
    p.add_argument("--apply", action="store_true", help="make the changes (default: dry run)")
    p.add_argument("--write-test", action="store_true", help="check: also put and delete one small object")
    p.add_argument("--max-pages", type=int, default=200, help="media-verify: pages to crawl")
    return p.parse_args(argv)


def cmd_check(site, write_test: bool) -> bool:
    from . import bucket as B
    from . import settings as S
    rows = []
    if site.get("JS3_BACKUP_BUCKET"):
        rows += B.check(site, "BACKUP", S.backup(site)["directory"].strip("/"), write_test)
    else:
        rows.append(("INFO", "backup: JS3_BACKUP_BUCKET not set (Akeeba part skipped)"))
    if site.get("JS3_MEDIA_BUCKET"):
        rows += B.check(site, "MEDIA", S.media(site)["directory"], write_test)
        if site.get("JS3_MEDIA_URL"):
            rows += _check_public_url(site)
    else:
        rows.append(("INFO", "media: JS3_MEDIA_BUCKET not set (media part skipped)"))
    rows += B.cost_checks(site, canary=write_test)
    for level, msg in rows:
        console.print(f"[{STYLE[level]}]{level:7}[/] ", end="")
        say(msg)
    return not any(level == "BLOCKER" for level, _ in rows)


def _check_public_url(site) -> list[tuple[str, str]]:
    """The public URL serves what's in the bucket: fetch one synced (or listed) object through it."""
    import requests
    from . import bucket as B
    from . import media as M
    from . import settings as S
    m = S.media(site)
    rel = next(iter(M.load_manifest(site).get("files", {})), None)
    if rel is None:
        s3 = B.client(site, "MEDIA")
        objs = s3.list_objects_v2(Bucket=m["bucket"], Prefix=(m["directory"] + "/") if m["directory"] else "",
                                  MaxKeys=20).get("Contents", [])
        obj = next((o for o in objs if not o["Key"].endswith("/")), None)
        if obj is None:
            return [("INFO", "media: the bucket folder is empty, so JS3_MEDIA_URL can't be tested yet "
                             "(media-verify checks it after the sync)")]
        rel = obj["Key"][len(m["directory"]) + 1:] if m["directory"] else obj["Key"]
    url = M.public_url(S.media_url(site), rel)
    try:
        st = requests.head(url, timeout=20, allow_redirects=True, headers={"Referer": site.url + "/"}).status_code
    except requests.RequestException as e:
        return [("BLOCKER", f"media: {url} unreachable ({type(e).__name__})")]
    return [("OK" if st == 200 else "BLOCKER", f"media: public URL check {url} → HTTP {st}"
             + ("" if st == 200 else " (JS3_MEDIA_URL must serve the bucket folder publicly)"))]


def cmd_status(remote, site) -> None:
    from . import akeeba as A
    from . import media as M
    from . import plugin as P
    st = A.status(remote)
    if not st.get("installed"):
        say("Akeeba Backup: not installed")
    else:
        say(f"Akeeba Backup {'Professional' if st['pro'] else 'Core'} {st['version']} on Joomla {st['joomla']}; "
            f"S3 engine {'present' if st['s3_engine'] else 'missing'}; Download ID {'set' if st['dlid_set'] else 'not set'}")
        t = Table(title="Akeeba profiles")
        for col in ("id", "profile", "post-processing", "bucket", "directory", "region", "delete local"):
            t.add_column(col)
        for pr in st["profiles"]:
            v = pr["values"]
            t.add_row(str(pr["id"]), pr["description"], str(v.get("akeeba.advanced.postproc_engine")),
                      str(v.get("engine.postproc.amazons3.bucket") or ""),
                      str(v.get("engine.postproc.amazons3.directory") or ""),
                      str(v.get("engine.postproc.amazons3.region") or ""),
                      str(v.get("engine.postproc.common.delete_after")))
        console.print(t)
    row = P.installed(remote)
    if row:
        params = json.loads(row["params"] or "{}")
        conns = [c.get("label") for c in (params.get("connections") or {}).values()]
        ver = json.loads(row["manifest_cache"] or "{}").get("version")
        say(f"plg_filesystem_js3 {ver}: {'enabled' if int(row['enabled']) else 'DISABLED'}; "
            f"connections: {', '.join(conns) or 'none'}")
    else:
        say("plg_filesystem_js3: not installed")
    man = M.load_manifest(site)
    n = len(man.get("files", {}))
    say(f"media: {n} file(s) synced to S3" + (f" (s3://{man.get('bucket')}/{man.get('directory')})" if n else ""))


def cmd_akeeba_verify(remote, site) -> int:
    from . import akeeba as A
    from . import bucket as B
    from . import settings as S
    st = A.status(remote)
    b = S.backup(site)
    s3 = B.client(site, "BACKUP")
    prefix = b["directory"].strip("/")
    keys = {o["Key"].rsplit("/", 1)[-1]: o for o in
            s3.list_objects_v2(Bucket=b["bucket"], Prefix=prefix + "/" if prefix else "").get("Contents", [])}
    bad = 0
    for bk in st.get("backups", []):
        remote_name = bk.get("remote_filename") or ""
        in_s3 = bk["archivename"] in keys
        ok = bk["status"] == "complete" and in_s3
        bad += 0 if ok or bk["profile_id"] != b["profile"] else 1
        console.print(f"[{'green' if ok else 'yellow'}]{'OK' if ok else 'CHECK':7}[/] ", end="")
        say(f"#{bk['id']} {bk['backupstart']} profile {bk['profile_id']} {bk['status']}: {bk['archivename']} "
            f"{'in S3' if in_s3 else 'not in S3'}{' (' + remote_name + ')' if remote_name else ''}"
            f"{'; local copy kept' if int(bk.get('filesexist') or 0) else ''}")
    if not st.get("backups"):
        say("no backups yet: take one (Akeeba Backup → Backup Now) and run akeeba-verify again")
    for level, msg in B.cost_checks(site, ("BACKUP",)):
        console.print(f"[{STYLE[level]}]{level:7}[/] ", end="")
        say(msg)
        bad += level == "BLOCKER"
    return bad


def main(argv=None):
    argv = argv if argv is not None else sys.argv[1:]
    if argv[:1] == ["build-plugin"]:
        from . import plugin as P
        P.build(say)
        return
    args = parse(argv)
    site = load_site(args.site)
    if args.cmd == "check":
        sys.exit(0 if cmd_check(site, args.write_test) else 1)

    from jmig.remote import Remote
    from . import akeeba as A
    from . import media as M
    from . import plugin as P
    with Remote(site) as r:
        if args.cmd == "status":
            cmd_status(r, site)
        elif args.cmd == "akeeba-pro":
            A.install_pro(r, site, args.apply, say)
        elif args.cmd == "akeeba-s3":
            A.configure_s3(r, site, args.apply, say)
        elif args.cmd == "akeeba-verify":
            sys.exit(1 if cmd_akeeba_verify(r, site) else 0)
        elif args.cmd == "media-plugin":
            P.install(r, args.apply, say)
            P.configure(r, site, args.apply, say)
        elif args.cmd == "media-sync":
            M.sync(r, site, args.apply, say)
        elif args.cmd == "media-rewrite":
            M.rewrite(r, site, args.apply, say)
        elif args.cmd == "media-verify":
            sys.exit(1 if M.verify(r, site, args.max_pages, say) else 0)
        elif args.cmd == "setup":
            say("── check")
            if not cmd_check(site, write_test=args.apply):
                sys.exit("Fix the BLOCKERs above first (bucket, keys or URL).")
            if site.get("JS3_BACKUP_BUCKET"):
                say("── akeeba-pro"); A.install_pro(r, site, args.apply, say)
                say("── akeeba-s3")
                if args.apply or A.status(r).get("s3_engine"):
                    A.configure_s3(r, site, args.apply, say)
                else:
                    say("DRYRUN (after installing Pro) set the profile to upload backups to S3")
            if site.get("JS3_MEDIA_BUCKET"):
                say("── media-plugin"); P.install(r, args.apply, say); P.configure(r, site, args.apply, say)
                say("── media-sync"); M.sync(r, site, args.apply, say)
                say("── media-rewrite")
                if M.load_manifest(site).get("files"):
                    M.rewrite(r, site, args.apply, say)
                else:
                    say("DRYRUN (after the sync) rewrite references to the S3 copies")
            if not args.apply:
                say("\n(dry run: nothing changed; add --apply to make these changes)")
            else:
                say(f"\nNext: take a backup, then `js3 {site.name} akeeba-verify` and `js3 {site.name} media-verify`.")
        elif args.cmd == "restore":
            if not args.file:
                sys.exit("restore needs the undo record: js3 <site> restore reports/<site>/changes/<file>.json")
            data = json.loads(Path(args.file).read_text())
            if data.get("site") != site.name:
                sys.exit(f"{args.file} belongs to {data.get('site')}, not {site.name}")
            if data.get("js3", {}).get("kind") == "akeeba_config":
                A.restore_config(r, data["js3"], args.apply, say)
            else:
                from jmig.fixes import restore
                restore(r, args.file, args.apply, log=say)
                r.end_writes()
            if not args.apply:
                say("\n(dry run: nothing changed; add --apply to restore)")
        if args.cmd in ("akeeba-pro", "akeeba-s3", "media-plugin", "media-sync", "media-rewrite") and not args.apply:
            say("\n(dry run: nothing changed; add --apply to make these changes)")


if __name__ == "__main__":
    main()
