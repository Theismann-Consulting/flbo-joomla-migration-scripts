"""jmig: Joomla migration toolkit.

    pipenv run jmig <site> <command> [options]
    pipenv run jmig status                     overview of every sites/*.env
    pipenv run jmig <site> run [--all]         push-button: run the next upgrade stage (resumable)

Sites come in dev/prod pairs named <name>-dev / <name>-prod. Rehearse each
stage on dev, then check `parity` before running the same stage on prod.

Commands
  run [--all] [--ack AREA[:TEXT]]... [--no-wait] [--restart] [--accept-regressions]
                                 the whole runbook for the next stage, self-healing and resumable;
                                 --all keeps going stage by stage until Joomla 6 or something stops it
  runs                           list this site's runs and where each one stands
  log [-f] [--stage S]           show (or follow) the latest run log
  locate                         find Joomla installs over SFTP (to set web_root)
  audit [--probe-php] [--check-update-sites]
                                 read-only pre-flight/post-upgrade report
  snapshot --label NAME          crawl the public site and save a snapshot
  compare A B                    diff two snapshots (labels or paths)
  db-check                       test the database connection (JMIG_DB_VIA: direct | ssh | http)
  backup-db [--label L] [--all-tables]
                                 gzip'd SQL dump over the direct DB connection
  fix <name> [--apply] [--via api|db]
       paths | clear-cache | disable-ext --id N.. | remove-orphans [--id N..] |
       disable-update-sites (--id N.. | --unreachable) | utf8mb4 |
       template-compat | disable-passwordless | schema-resume | removed-api | template-copy
  diagnose [URL..] [--allow-prod] stack trace for a broken page (debug mode for a few seconds)
  visual [--reference URL] [--label L]
                                 every page vs a baseline: screenshots, pixel diff, structure, JS errors
                                 → reports/<site>/visual/<label>/report.html
  restore <undo.json> [--apply]  revert a recorded fix
  cleanup                        remove any jmig temporary files (DB bridge / PHP probe) from the server
  parity [--label L] [--against DEV]
                                 compare this (prod) site's latest audit with its dev twin's
                                 latest audit labelled L (dev: JMIG_DEV_SITE, else <name>-dev)

Fixes are dry runs unless --apply. Fixes that write to the database need
an explicit `--via db`. Where the J4+ Web Services API can do the job,
use `--via api` (token in JMIG_API_TOKEN).

Settings and credentials: sites/<site>.env (template: sites/site.env.example).
"""
from __future__ import annotations

import argparse
import json
import posixpath
import stat
import sys

from rich.console import Console
from rich.table import Table

from .config import load_site, timestamp

console = Console()
LEVEL_STYLE = {"BLOCKER": "bold red", "WARN": "yellow", "INFO": "cyan", "OK": "green"}
DB_FIXES = {"disable-ext", "remove-orphans", "disable-update-sites", "utf8mb4",
            "disable-passwordless", "schema-resume", "removed-api"}
FILE_FIXES = {"template-compat", "template-copy"}
API_FIXES = {"disable-ext", "disable-passwordless"}  # fixes with an API route (plugins only, J4+)


def parse(argv):
    p = argparse.ArgumentParser(prog="jmig", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("site")
    sub = p.add_subparsers(dest="cmd", required=True)
    l = sub.add_parser("locate"); l.add_argument("--depth", type=int, default=3); l.add_argument("--start", default="/")
    a = sub.add_parser("audit")
    a.add_argument("--probe-php", action="store_true")
    a.add_argument("--check-update-sites", action="store_true")
    a.add_argument("--label", default=None, help="tag this audit, e.g. pre-4.4 (used by parity)")
    s = sub.add_parser("snapshot")
    s.add_argument("--label", default=None); s.add_argument("--max-pages", type=int, default=400)
    s.add_argument("--delay", type=float, default=0.25); s.add_argument("--no-images", action="store_true")
    c = sub.add_parser("compare"); c.add_argument("a"); c.add_argument("b")
    sub.add_parser("db-check")
    sub.add_parser("cleanup")
    vi = sub.add_parser("visual"); vi.add_argument("--reference", default=None)
    vi.add_argument("--label", default=None); vi.add_argument("--open", action="store_true")
    dg = sub.add_parser("diagnose"); dg.add_argument("url", nargs="*", help="pages to check (default: home page)")
    dg.add_argument("--allow-prod", action="store_true")
    b = sub.add_parser("backup-db"); b.add_argument("--label", default="manual"); b.add_argument("--all-tables", action="store_true")
    f = sub.add_parser("fix")
    f.add_argument("name", choices=["paths", "clear-cache", "disable-ext", "remove-orphans", "disable-update-sites",
                                    "utf8mb4", "template-compat", "disable-passwordless",
                                    "schema-resume", "removed-api", "template-copy"])
    f.add_argument("--apply", action="store_true"); f.add_argument("--via", choices=["api", "db"])
    f.add_argument("--id", type=int, action="append", default=[]); f.add_argument("--force", action="store_true")
    f.add_argument("--unreachable", action="store_true")
    r = sub.add_parser("restore"); r.add_argument("file"); r.add_argument("--apply", action="store_true")
    r.add_argument("--via", choices=["api", "db"], default="db")
    rn = sub.add_parser("run")
    rn.add_argument("--all", action="store_true", help="continue stage by stage until Joomla 6")
    rn.add_argument("--ack", action="append", default=[], help="accept a blocker: AREA or AREA:TEXT")
    rn.add_argument("--no-wait", action="store_true", help="stop at manual steps instead of watching for them")
    rn.add_argument("--restart", action="store_true", help="discard this stage's saved progress")
    rn.add_argument("--accept-regressions", action="store_true")
    rn.add_argument("--wait-timeout", type=int, default=4 * 3600, help="seconds to watch a manual step")
    sub.add_parser("runs")
    lg = sub.add_parser("log"); lg.add_argument("-f", "--follow", action="store_true"); lg.add_argument("--stage")
    pa = sub.add_parser("parity"); pa.add_argument("--against", default=None)
    pa.add_argument("--label", default=None, help="use dev's latest audit with this label, e.g. pre-4.4")
    return p.parse_args(argv)


def cmd_status():
    from .parity import status_rows
    t = Table(title="jmig sites")
    for col in ("site", "joomla", "php", "blockers", "warnings", "audited", "run"):
        t.add_column(col)
    for r in status_rows():
        b = r["blockers"]
        style = "bold red" if isinstance(b, int) and b else ("green" if b == 0 else "")
        t.add_row(r["site"], str(r["joomla"]), str(r.get("php", "-")), f"[{style}]{b}[/]" if style else str(b),
                  str(r["warnings"]), r["audited"], r.get("run", "-"))
    console.print(t)


def cmd_parity(site, against, label=None):
    from .parity import STALE_HOURS, _age_hours, compare, latest_audit
    from .config import dev_twin
    dev_name = dev_twin(site, against)
    dev_f, prod_f = latest_audit(dev_name, label), latest_audit(site.name)
    if not dev_f or not prod_f:
        sys.exit(f"Need an audit of both sites first (dev: {dev_f or 'none'}, prod: {prod_f or 'none'}).")
    console.print(f"Parity: {dev_name} ({dev_f.name}) → {site.name} ({prod_f.name})")
    for f in (dev_f, prod_f):
        if _age_hours(f) > STALE_HOURS:
            console.print(f"[yellow]Note: {f} is {_age_hours(f):.0f}h old; re-audit for an accurate comparison.[/]")
    results, _ = compare(dev_f, prod_f)
    order = {"BLOCKER": 0, "WARN": 1, "INFO": 2, "OK": 3}
    for level, msg in sorted(results, key=lambda x: order[x[0]]):
        console.print(f"[{LEVEL_STYLE[level]}]{level:7}[/] {msg}", highlight=False)
    if any(l == "BLOCKER" for l, _ in results):
        console.print("\n[bold red]Prod differs from what dev rehearsed. Resolve, or rehearse again on dev.[/]")
        sys.exit(1)


def _graceful_signals() -> None:
    """Ctrl-C (SIGINT), terminal closed (SIGHUP) or `kill` (SIGTERM) → the same clean teardown.
    SIGINT is set explicitly because a process started in the background inherits it as ignored."""
    import signal

    def handler(signum, frame):
        raise KeyboardInterrupt(f"signal {signum}")
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, handler)


def main(argv=None):
    _graceful_signals()
    argv = argv if argv is not None else sys.argv[1:]
    if argv[:1] == ["status"]:
        return cmd_status()
    args = parse(argv)
    site = load_site(args.site)
    if args.cmd == "parity":
        return cmd_parity(site, args.against, args.label)
    if args.cmd == "visual":
        from . import snapshot as S
        from . import visual as V
        ref = args.reference or site.get("JMIG_REFERENCE_URL") or None
        snaps = sorted(site.subdir("snapshots").glob("*.json"), key=lambda p: p.stat().st_mtime)
        if snaps:
            snap = json.loads(snaps[-1].read_text())
            console.print(f"pages from snapshot {snaps[-1].stem}")
        else:
            console.print("no snapshot yet: crawling…")
            snap = S.crawl(site)
        paths = V.site_paths(snap, site.url)
        res = V.run(site, paths, args.label or f"visual-{timestamp()}", reference=ref,
                    progress=lambda m: console.print(m, markup=False, highlight=False))
        c = res["counts"]
        for r in sorted(res["rows"], key=lambda r: {"PROBLEM": 0, "REVIEW": 1, "OK": 2}[r["verdict"]]):
            if r["verdict"] != "OK":
                style = "bold red" if r["verdict"] == "PROBLEM" else "yellow"
                console.print(f"[{style}]{r['verdict']:7}[/] ", end="")
                console.print(f"{r['path']}  {'; '.join(r['reasons'][:3])}", markup=False, highlight=False)
        console.print(f"\n[bold]PROBLEM {c['PROBLEM']}  REVIEW {c['REVIEW']}  OK {c['OK']}[/] → {res['report']}")
        if args.open:
            import subprocess
            subprocess.run(["open", str(res["report"])], check=False)
        sys.exit(1 if c["PROBLEM"] else 0)
    if args.cmd == "run":
        from .pipeline import Pipeline
        p = Pipeline(site, no_wait=args.no_wait, acks=args.ack, wait_timeout=args.wait_timeout,
                     accept_regressions=args.accept_regressions)
        sys.exit(p.run(all_stages=args.all, restart=args.restart))
    if args.cmd == "runs":
        from .pipeline import open_runs
        t = Table(title=f"runs: {site.name}")
        for col in ("stage", "status", "current / stopped at", "started", "note"):
            t.add_column(col)
        for st in open_runs(site):
            cur = st.get("current_step", "-")
            note = st.get("attention") or st.get("steps", {}).get(cur, {}).get("waiting_for", "")
            t.add_row(st["stage"], st.get("status", "?"), cur, st.get("created", ""), str(note)[:80])
        console.print(t)
        return
    if args.cmd == "log":
        from .pipeline import open_runs, run_dir
        runs = open_runs(site)
        stage = args.stage or (runs[-1]["stage"] if runs else None)
        if not stage:
            sys.exit("No runs yet.")
        path = run_dir(site, stage) / "run.log"
        if args.follow:
            import subprocess
            subprocess.call(["tail", "-n", "60", "-f", str(path)])
        else:
            console.print(path.read_text()[-12000:], markup=False, highlight=False)
        return

    if args.cmd in ("snapshot", "compare"):
        from . import snapshot as S
        if args.cmd == "snapshot":
            label = args.label or f"snap-{timestamp()}"
            console.print(f"Crawling {site.url} (max {args.max_pages} pages)…")
            snap = S.crawl(site, args.max_pages, args.delay, not args.no_images)
            path = S.save(site, snap, label)
            for shot in S.screenshots(site, label):
                console.print(f"screenshot: {shot}", highlight=False)
            for issue in snap.get("style_issues", []):
                console.print(f"[yellow]home page: {issue}[/]")
            errs = sum(1 for p in snap["pages"].values() if p.get("errors"))
            bad = sum(1 for p in snap["pages"].values() if p.get("status", 0) >= 400 or p.get("status") == 0)
            console.print(f"{len(snap['pages'])} pages, {bad} non-2xx/3xx, {errs} with error markers, "
                          f"{len(snap['broken_images'])} broken images of {snap['images_checked']}, "
                          f"{len(snap.get('broken_assets', {}))} broken CSS/JS of {snap.get('assets_checked', 0)}, "
                          f"{snap['unvisited']} queued but not visited → {path}")
        else:
            for line in S.compare(S.load(site, args.a), S.load(site, args.b)):
                console.print(line, markup=False)
        return

    from .remote import Remote
    with Remote(site) as r:
        if args.cmd == "locate":
            from collections import deque
            # Breadth-first, one SFTP round trip per folder. Stops descending at a Joomla
            # root and skips folders that never contain one.
            skip = {"images", "media", "cache", "tmp", "logs", "administrator", "components", "modules",
                    "plugins", "templates", "libraries", "language", "layouts", "includes", "cli", "bin",
                    "api", "node_modules", "vendor", ".git", ".svn", "backup", "backups", "tmp_upload"}
            queue, found, scanned = deque([(args.start, 0)]), 0, 0
            with console.status("scanning…") as status:
                while queue:
                    cur, depth = queue.popleft()
                    status.update(f"scanning {cur}  ({scanned} folders, {found} found, {len(queue)} queued)")
                    entries = r.listdir(cur)
                    scanned += 1
                    names = {a.filename: a for a in entries}
                    if "configuration.php" in names and ("libraries" in names or "administrator" in names):
                        saved = site.web_root
                        site.web_root = cur
                        v = r.joomla_version()
                        r._cfg = None
                        try:
                            live = r.joomla_config().get("live_site", "")
                        except SystemExit:
                            live = "?"
                        r._cfg = None
                        site.web_root = saved
                        console.print(f"{cur}  Joomla {v or '?'}  live_site={live or '(empty)'}", highlight=False)
                        found += 1
                        continue  # don't descend into a Joomla install
                    if depth >= args.depth:
                        continue
                    for a in sorted(entries, key=lambda x: x.filename):
                        if stat.S_ISDIR(a.st_mode or 0) and a.filename not in skip and not a.filename.startswith("."):
                            queue.append((posixpath.join(cur, a.filename), depth + 1))
            console.print(f"{found} install(s) found in {scanned} folders. Current JMIG_WEB_ROOT: {site.web_root}")

        elif args.cmd == "audit":
            from .audit import Audit
            au = Audit(r, site, probe_php=args.probe_php, check_update_sites=args.check_update_sites)
            au.run()
            t = Table(show_lines=False, expand=True)
            t.add_column("Level", no_wrap=True); t.add_column("Area", no_wrap=True); t.add_column("Finding")
            order = {"BLOCKER": 0, "WARN": 1, "INFO": 2, "OK": 3}
            for fnd in sorted(au.findings, key=lambda x: order[x.level]):
                body = fnd.title + "".join(f"\n  {d}" for d in fnd.detail[:15])
                if len(fnd.detail) > 15:
                    body += f"\n  … {len(fnd.detail) - 15} more (see report)"
                if fnd.action:
                    body += f"\n  → {fnd.action}"
                t.add_row(f"[{LEVEL_STYLE[fnd.level]}]{fnd.level}[/]", fnd.area, body)
            console.print(t)
            from .audit import save as save_audit
            md, _ = save_audit(au, site, args.label)
            c = au.summary()
            console.print(f"\n[bold]{c.get('BLOCKER', 0)} blockers, {c.get('WARN', 0)} warnings[/] → {md}")
            sys.exit(1 if c.get("BLOCKER") else 0)

        elif args.cmd == "diagnose":
            from .config import site_role
            from .diagnose import diagnose
            if site_role(site) == "prod" and not args.allow_prod:
                sys.exit("diagnose briefly shows Joomla debug output publicly; on prod pass --allow-prod")
            urls = [u if u.startswith("http") else f"{site.url}/{u.lstrip('/')}" for u in (args.url or [""])]
            for d in diagnose(r, site, urls, log=lambda m: console.print(m, markup=False)):
                console.print(f"\n{d['url']}  HTTP {d['status']}\n  error: {d['message']}", markup=False, highlight=False)
                for s_ in d.get("suspects", []):
                    console.print(f"  suspect: {s_}", markup=False, highlight=False)
                for f_ in d["frames"][:8]:
                    console.print(f"  frame:   {f_}", markup=False, highlight=False)

        elif args.cmd == "cleanup":
            _ = r.sftp  # connecting sweeps leftovers
            removed, remaining = r.cleanup_server_files()
            if remaining:
                sys.exit(f"Could not remove: {', '.join(remaining)}")
            console.print("No jmig files on the server.")

        elif args.cmd == "db-check":
            v = r.scalar("SELECT VERSION()")
            n = r.scalar("SELECT COUNT(*) FROM information_schema.TABLES WHERE TABLE_SCHEMA = DATABASE() "
                         "AND TABLE_NAME LIKE %s", (r.prefix.replace("_", "\\_") + "%",))
            console.print(f"Connected: {v}; database {r.scalar('SELECT DATABASE()')}; "
                          f"{n} tables with prefix {r.prefix}", highlight=False)

        elif args.cmd == "backup-db":
            from .backup import dump
            out = dump(r, site, args.label, args.all_tables, progress=lambda m: console.print(m, markup=False))
            console.print(f"Saved {out} ({out.stat().st_size/1e6:.1f} MB)")

        elif args.cmd == "fix":
            from .fixes import Fixer
            api = None
            if args.apply and args.name in DB_FIXES:
                if args.via is None:
                    routes = "--via api (J4+ plugins) or --via db" if args.name in API_FIXES else "--via db"
                    sys.exit(f"`fix {args.name} --apply` changes the site; choose the route explicitly: {routes}. "
                             "Run without --apply first to see what would change.")
                if args.via == "api":
                    if args.name not in API_FIXES:
                        sys.exit(f"`{args.name}` has no Web Services API route; use --via db (or do it in the admin UI).")
                    from .api import JoomlaAPI
                    api = JoomlaAPI(site)
            fx = Fixer(r, site, apply=args.apply, log=lambda m: console.print(m, markup=False))
            {
                "paths": fx.paths,
                "clear-cache": fx.clear_cache,
                "disable-ext": lambda: fx.disable_ext(args.id, args.force, api=api),
                "remove-orphans": lambda: fx.remove_orphans(args.id or None),
                "disable-update-sites": lambda: fx.disable_update_sites(args.id or None, args.unreachable),
                "utf8mb4": lambda: fx.utf8mb4(),
                "template-compat": lambda: fx.template_compat(),
                "disable-passwordless": lambda: fx.disable_passwordless(api=api),
                "schema-resume": lambda: fx.schema_resume(),
                "removed-api": lambda: fx.removed_api(),
                "template-copy": lambda: fx.template_copy(),
            }[args.name]()
            if not args.apply:
                console.print("\n(dry run: nothing changed; add --apply to make these changes)")

        elif args.cmd == "restore":
            from .fixes import restore
            api = None
            if args.via == "api":
                from .api import JoomlaAPI
                api = JoomlaAPI(site)
            restore(r, args.file, args.apply, log=lambda m: console.print(m, markup=False), api=api)


if __name__ == "__main__":
    main()
