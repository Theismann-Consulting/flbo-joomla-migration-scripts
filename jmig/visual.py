"""Page-by-page comparison of a site against a baseline: screenshots, pixel diff, structure, JS errors.

Baseline is either
  * a reference site with the same page paths (`--reference https://www.example.org`, or JMIG_REFERENCE_URL), or
  * the same site's pages captured earlier (e.g. before an upgrade stage): `capture()` then `compare()`.

Each page gets a verdict:
  OK       looks and behaves the same
  REVIEW   looks different, but structure is intact (content edits, small layout shifts)
  PROBLEM  something is broken: status, missing headings/forms/images, lost text, unstyled
           Joomla markup, or JavaScript errors that the baseline didn't have
Output: reports/<site>/visual/<label>/report.html (+ screenshots and diff images).
"""
from __future__ import annotations

import difflib
import html as htmllib
import json
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

from .config import Site, timestamp
from .snapshot import CHROME_PATHS, check_core_markup_styles

WIDTH, HEIGHT = 1300, 1600
PIXEL_REVIEW = 0.05   # >5% of content tiles changed (moved content excluded) → REVIEW
TEXT_PROBLEM = 0.85   # text similarity below this → PROBLEM
TOKEN_RE = re.compile(r"^[0-9a-f]{32}$")
IGNORE_JS = re.compile(r"recaptcha|google|gstatic|favicon|Permissions-Policy|deprecated", re.I)


def chrome() -> str | None:
    import shutil
    return next((c for c in CHROME_PATHS if Path(c).exists()), None) or shutil.which("google-chrome")


def slug(url: str) -> str:
    p = urlparse(url)
    s = (p.path.strip("/") or "home") + (f"_{p.query}" if p.query else "")
    return re.sub(r"[^A-Za-z0-9._-]+", "_", s)[:120]


def page_struct(html: str) -> dict:
    soup = BeautifulSoup(html, "html.parser")
    title = soup.title.get_text(strip=True) if soup.title else ""
    for t in soup(["script", "style", "noscript"]):
        t.decompose()
    heads = [re.sub(r"\s+", " ", h.get_text(" ", strip=True)).lower() for h in soup.find_all(["h1", "h2", "h3"])]
    inputs = sorted({i.get("name") for i in soup.find_all(["input", "textarea", "select"])
                     if i.get("name") and not TOKEN_RE.match(i.get("name")) and i.get("type") != "hidden"})
    from urllib.parse import unquote
    imgs = sorted({unquote(urlparse(i.get("src", "")).path) for i in soup.find_all("img") if i.get("src")})  # %20 == space
    text = re.sub(r"\s+", " ", soup.get_text(" ", strip=True))
    return {"title": title, "headings": [h for h in heads if h.strip()], "inputs": inputs, "images": imgs,
            "text": text[:20000]}


def shoot(url: str, out: Path) -> list[str]:
    """Screenshot `url` to `out`; returns JavaScript console errors."""
    exe = chrome()
    if not exe:
        return []
    out.parent.mkdir(parents=True, exist_ok=True)
    try:
        p = subprocess.run([exe, "--headless=new", "--disable-gpu", "--hide-scrollbars", "--enable-logging=stderr",
                            "--v=0", "--virtual-time-budget=4000", f"--window-size={WIDTH},{HEIGHT}",
                            f"--screenshot={out}", url], capture_output=True, text=True, timeout=90)
    except (OSError, subprocess.TimeoutExpired):
        return ["(screenshot timed out)"]
    errs = []
    for line in p.stderr.splitlines():
        if ":CONSOLE" in line and ("Uncaught" in line or "Error" in line or "error" in line):
            msg = re.sub(r"^.*?CONSOLE[^\]]*\]\s*", "", line)
            if not IGNORE_JS.search(msg):
                errs.append(msg[:300])
    return errs


def capture(site_url: str, paths: list[str], outdir: Path, workers: int = 4, progress=print) -> dict:
    """Fetch + screenshot every path of `site_url`. Returns {path: record} and saves capture.json."""
    outdir.mkdir(parents=True, exist_ok=True)
    s = requests.Session()
    s.headers["User-Agent"] = "jmig-visual/1.0"
    css_cache: dict = {}

    def one(path: str) -> tuple[str, dict]:
        url = urljoin(site_url.rstrip("/") + "/", path.lstrip("/"))
        bust = url + ("&" if "?" in url else "?") + f"jmigv={int(time.time())}"
        for attempt in range(3):  # shared hosts reset some parallel connections: retry before judging
            try:
                r = requests.get(bust, timeout=60, headers={"User-Agent": "jmig-visual/1.0"})
                status, body = r.status_code, r.text
                break
            except requests.RequestException as exc:
                if attempt == 2:
                    return path, {"url": url, "status": 0, "error": str(exc)}
                time.sleep(2 * (attempt + 1))
        rec = {"url": url, "status": status, **page_struct(body)}
        rec["style_issues"] = check_core_markup_styles(s, bust) if "html" in r.headers.get("Content-Type", "") else []
        shot = outdir / f"{slug(url)}.png"
        rec["js_errors"] = shoot(bust, shot)
        rec["screenshot"] = str(shot) if shot.exists() else None
        return path, rec

    results = {}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for i, (path, rec) in enumerate(pool.map(one, paths), 1):
            results[path] = rec
            if i % 10 == 0:
                progress(f"    captured {i}/{len(paths)} pages")
    (outdir / "capture.json").write_text(json.dumps(results, indent=1))
    return results


TILE, SEARCH_Y, SEARCH_X, TILE_TOL = 24, 24, 6, 14  # at half resolution: 48px tiles, ±48px / ±12px search


def _gray(path: str):
    import numpy as np
    from PIL import Image
    im = Image.open(path).convert("L")
    return np.asarray(im.resize((im.width // 2, im.height // 2)), dtype=np.int16)


def _changed_tiles(src, ref):
    """Tiles of `src` with content that have no close match in `ref` near the same place."""
    import numpy as np
    from numpy.lib.stride_tricks import sliding_window_view
    h, w = src.shape
    pad = np.pad(ref, ((SEARCH_Y, SEARCH_Y + TILE), (SEARCH_X, SEARCH_X + TILE)), constant_values=255)
    changed, ink = [], 0
    for y in range(0, h - TILE + 1, TILE):
        for x in range(0, w - TILE + 1, TILE):
            t = src[y:y + TILE, x:x + TILE]
            if t.min() > 235:
                continue  # blank tile
            ink += 1
            region = pad[y:y + TILE + 2 * SEARCH_Y, x:x + TILE + 2 * SEARCH_X]
            win = sliding_window_view(region, (TILE, TILE))
            best = np.abs(win - t).mean(axis=(2, 3)).min()
            if best > TILE_TOL:
                changed.append((y, x))
    return changed, ink


def pixel_diff(a: str | None, b: str | None, out: Path) -> float | None:
    """How much of the page looks different (moved content doesn't count); writes baseline | current | changes."""
    if not (a and b and Path(a).exists() and Path(b).exists()):
        return None
    from PIL import Image, ImageDraw
    A, B = _gray(a), _gray(b)
    ch_b, ink_b = _changed_tiles(B, A)   # new/altered in current
    ch_a, ink_a = _changed_tiles(A, B)   # gone from baseline
    share = max(len(ch_b) / ink_b if ink_b else 0.0, len(ch_a) / ink_a if ink_a else 0.0)
    ia, ib = Image.open(a).convert("RGB"), Image.open(b).convert("RGB")
    overlay = ib.point(lambda v: int(v * 0.35 + 165))
    d = ImageDraw.Draw(overlay)
    for y, x in ch_b:
        d.rectangle([x * 2, y * 2, (x + TILE) * 2, (y + TILE) * 2], outline=(220, 0, 0), width=3)
    for y, x in ch_a:  # where content disappeared, marked on the baseline position
        d.rectangle([x * 2, y * 2, (x + TILE) * 2, (y + TILE) * 2], outline=(0, 90, 220), width=2)
    w, h = max(ia.width, ib.width), max(ia.height, ib.height)
    sheet = Image.new("RGB", (w * 3 + 20, h), "white")
    for i, im in enumerate((ia, ib, overlay)):
        sheet.paste(im, (i * (w + 10), 0))
    sheet.thumbnail((1800, 1800))
    out.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out)
    return share


def judge(base: dict, cur: dict) -> tuple[str, list[str]]:
    problems, notes = [], []
    if cur.get("status") != base.get("status"):
        (problems if (cur.get("status") or 0) >= 400 or not cur.get("status") else notes).append(
            f"HTTP {base.get('status')} → {cur.get('status')}")
    if (cur.get("status") or 0) >= 400:
        return "PROBLEM", problems or [f"HTTP {cur.get('status')}"]
    def present(h: str) -> bool:  # fuzzy: content edits like "(DEV)" in a heading aren't a missing heading
        return any(h == c or h in c or c in h or difflib.SequenceMatcher(None, h, c).ratio() >= 0.8
                   for c in cur.get("headings", []))
    lost_h = [h for h in base.get("headings", []) if not present(h)]
    if lost_h:
        problems.append("missing headings: " + ", ".join(f"'{h}'" for h in lost_h[:5]))
    lost_in = [i for i in base.get("inputs", []) if i not in cur.get("inputs", [])]
    if lost_in:
        problems.append("missing form fields: " + ", ".join(lost_in[:8]))
    # only content/template images count; /media/ holds Joomla's own layout assets, which J4 replaced
    from urllib.parse import unquote
    cur_imgs = {unquote(i) for i in cur.get("images", [])}
    lost_img = [i for i in base.get("images", []) if unquote(i) not in cur_imgs and "/media/" not in i]
    if lost_img:
        problems.append("missing images: " + ", ".join(lost_img[:5]))
    ratio = difflib.SequenceMatcher(None, base.get("text", ""), cur.get("text", ""), autojunk=False).quick_ratio()
    if ratio < TEXT_PROBLEM:
        problems.append(f"page text only {ratio:.0%} similar")
    elif ratio < 0.98:
        notes.append(f"text {ratio:.0%} similar")
    new_style = [i for i in cur.get("style_issues", []) if i not in base.get("style_issues", [])]
    problems += [f"unstyled markup: {i}" for i in new_style]
    new_js = [e for e in cur.get("js_errors", []) if e not in base.get("js_errors", [])]
    problems += [f"JS error: {e}" for e in new_js[:3]]
    new_h = [h for h in cur.get("headings", []) if not any(h == b or h in b or b in h for b in base.get("headings", []))]
    if len(new_h) >= 2:
        notes.append("sections now shown that weren't before: " + ", ".join(f"'{h}'" for h in new_h[:4]))
    added_in = [i for i in cur.get("inputs", []) if i not in base.get("inputs", [])]
    if added_in:
        notes.append("new form fields: " + ", ".join(added_in[:6]))
    return ("PROBLEM" if problems else "OK"), problems + notes


# Joomla's own user pages (login/registration/reset) change layout and URL between versions by design
CORE_FORM_PAGES = re.compile(r"/component/users|option=com_users|view=(registration|reset|remind|login)")


def compare(baseline: dict, current: dict, outdir: Path, baseline_label: str, current_label: str) -> dict:
    rows = []
    for path in sorted(set(baseline) | set(current)):
        b, c = baseline.get(path), current.get(path)
        if not c:
            rows.append({"path": path, "verdict": "PROBLEM", "reasons": ["page missing from current site"]})
            continue
        if not b:
            rows.append({"path": path, "verdict": "OK", "reasons": ["new page (no baseline)"], "cur": c})
            continue
        verdict, reasons = judge(b, c)
        if verdict == "PROBLEM" and CORE_FORM_PAGES.search(path) and (c.get("status") or 0) < 400:
            verdict, reasons = "REVIEW", reasons + ["Joomla core user page: layout changes by design"]
        pd = pixel_diff(b.get("screenshot"), c.get("screenshot"), outdir / "diff" / f"{slug(c['url'])}.png")
        if pd is not None:
            reasons.append(f"{pd:.0%} of the page looks different")
            if verdict == "OK" and pd > PIXEL_REVIEW:
                verdict = "REVIEW"
        rows.append({"path": path, "verdict": verdict, "reasons": reasons, "pixels": pd, "base": b, "cur": c,
                     "sheet": str(outdir / "diff" / f"{slug(c['url'])}.png") if pd is not None else None})
    counts = {v: sum(1 for r in rows if r["verdict"] == v) for v in ("PROBLEM", "REVIEW", "OK")}
    report = outdir / "report.html"
    report.write_text(render(rows, counts, baseline_label, current_label, outdir))
    (outdir / "results.json").write_text(json.dumps(
        [{k: v for k, v in r.items() if k not in ("base", "cur")} for r in rows], indent=1))
    return {"counts": counts, "report": report, "rows": rows}


def render(rows, counts, base_label, cur_label, outdir: Path) -> str:
    esc = htmllib.escape
    order = {"PROBLEM": 0, "REVIEW": 1, "OK": 2}
    colors = {"PROBLEM": "#b42318", "REVIEW": "#b54708", "OK": "#067647"}
    body = []
    for r in sorted(rows, key=lambda r: (order[r["verdict"]], r["path"])):
        sheet = Path(r["sheet"]).relative_to(outdir) if r.get("sheet") else None
        url = (r.get("cur") or {}).get("url", r["path"])
        body.append(
            f"<details{' open' if r['verdict'] != 'OK' else ''}><summary><b style='color:{colors[r['verdict']]}'>"
            f"{r['verdict']}</b> &nbsp; <a href='{esc(url)}'>{esc(r['path'] or '/')}</a> &nbsp; "
            f"<span class=m>{esc('; '.join(r['reasons'][:4]))}</span></summary>"
            + "".join(f"<div class=m>• {esc(x)}</div>" for x in r["reasons"])
            + (f"<a href='{sheet}'><img src='{sheet}' loading=lazy></a>" if sheet else "")
            + "</details>")
    return f"""<!doctype html><meta charset=utf-8><title>jmig visual check</title>
<style>body{{font:14px -apple-system,Segoe UI,sans-serif;margin:24px;max-width:1500px}}
details{{border:1px solid #ddd;border-radius:6px;margin:8px 0;padding:8px 12px}}summary{{cursor:pointer}}
.m{{color:#555;font-size:13px}}img{{max-width:100%;margin-top:8px;border:1px solid #eee}}
.k{{display:inline-block;margin-right:18px;font-size:16px}}</style>
<h1>jmig visual check</h1>
<p>Baseline: <b>{esc(base_label)}</b> &nbsp; → &nbsp; Current: <b>{esc(cur_label)}</b> &nbsp; ({timestamp()})</p>
<p><span class=k style='color:#b42318'>PROBLEM {counts['PROBLEM']}</span><span class=k style='color:#b54708'>
REVIEW {counts['REVIEW']}</span><span class=k style='color:#067647'>OK {counts['OK']}</span></p>
<p class=m>Images: baseline | current | changes (red = new or altered, blue = gone). Content that only moved isn't marked.</p>
{''.join(body)}"""


def site_paths(snap: dict, base_url: str) -> list[str]:
    """Page paths from a snapshot (HTML pages that loaded), relative to the site root."""
    root = urlparse(base_url).path.rstrip("/")
    out = []
    for url, p in snap["pages"].items():
        if p.get("status") == 200 and "html" in p.get("ctype", "html"):
            u = urlparse(url)
            path = u.path[len(root):] if u.path.startswith(root) else u.path
            out.append((path or "/") + (f"?{u.query}" if u.query else ""))
    return sorted(set(out))


def run(site: Site, paths: list[str], label: str, reference: str | None = None,
        baseline_dir: Path | None = None, progress=print) -> dict:
    """Capture the site, then compare with a reference site or an earlier capture."""
    out = site.subdir("visual") / label
    progress(f"capturing {len(paths)} pages of {site.url}")
    cur = capture(site.url, paths, out / "current", progress=progress)
    if reference:
        progress(f"capturing the same pages on the reference {reference}")
        base = capture(reference, paths, out / "baseline", progress=progress)
        base_label = reference
    elif baseline_dir and (baseline_dir / "capture.json").exists():
        base = json.loads((baseline_dir / "capture.json").read_text())
        base_label = f"{site.url} ({baseline_dir.parent.name})"
    else:
        raise SystemExit("No baseline: pass --reference URL, or capture one first (pipeline does this before upgrading).")
    return compare(base, cur, out, base_label, site.url)
