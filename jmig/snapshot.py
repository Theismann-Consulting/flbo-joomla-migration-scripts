"""Crawl the public site and record a snapshot; compare two snapshots.

Use before and after each upgrade stage to catch regressions: pages that
disappeared, changed status, lost most of their text, show PHP errors or
untranslated language strings, or reference broken images.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from collections import deque
from pathlib import Path
from urllib.parse import urldefrag, urljoin, urlparse

import requests
from bs4 import BeautifulSoup

from .config import Site, timestamp
from .knowledge import ERROR_MARKERS, UNTRANSLATED_MARKERS

SKIP_EXT = re.compile(r"\.(jpe?g|png|gif|webp|svg|ico|pdf|zip|docx?|xlsx?|pptx?|mp[34]|mov|avi|css|js|xml|txt|ics|csv|woff2?|ttf)$", re.I)
SKIP_QUERY = re.compile(r"(task=|format=(feed|raw|json)|tmpl=component|print=1|logout|return=|view=reset|view=remind|"
                        r"option=com_users&view=registration|start=\d{3,}|limitstart=\d{3,})", re.I)
ERR_RX = re.compile("|".join(ERROR_MARKERS))
LANG_RX = re.compile("|".join(UNTRANSLATED_MARKERS))
UA = "jmig-migration-snapshot/1.0"


def _norm(url: str) -> str:
    url, _ = urldefrag(url)
    return url.rstrip("/") if urlparse(url).path not in ("", "/") else url.rstrip("/") + "/"


def crawl(site: Site, max_pages: int = 400, delay: float = 0.25, check_images: bool = True,
          extra_urls: list[str] | None = None, progress=None) -> dict:
    base = urlparse(site.url)
    s = requests.Session()
    s.headers["User-Agent"] = UA
    start = _norm(site.url + "/")
    queue = deque([start] + [_norm(urljoin(start, u)) for u in (extra_urls or [])])
    seen = set(queue)
    pages: dict[str, dict] = {}
    images: dict[str, set] = {}
    assets: dict[str, set] = {}  # same-site CSS/JS each page loads
    while queue and len(pages) < max_pages:
        url = queue.popleft()
        try:
            r = s.get(url, timeout=30, allow_redirects=True)
        except requests.RequestException as exc:
            pages[url] = {"status": 0, "error": type(exc).__name__}
            continue
        rec = {"status": r.status_code, "final_url": _norm(r.url) if r.url != url else None,
               "ctype": r.headers.get("Content-Type", "").split(";")[0]}
        if "html" in rec["ctype"]:
            soup = BeautifulSoup(r.text, "html.parser")
            title = soup.title.get_text(strip=True) if soup.title else ""
            for t in soup(["script", "style", "noscript"]):
                t.decompose()
            text = re.sub(r"\s+", " ", soup.get_text(" ", strip=True))
            rec.update(title=title, text_len=len(text), text_hash=hashlib.sha1(text.encode()).hexdigest()[:12],
                       errors=sorted(set(m.group(0)[:80] for m in ERR_RX.finditer(r.text))
                                     | set(m.group(0) for m in LANG_RX.finditer(text)))[:10],
                       raw_tags=sorted(set(re.findall(r"\{(?!/)[a-z][\w-]{1,30}[\s}][^{}]{0,40}\}?", text)))[:10])
            full = BeautifulSoup(r.text, "html.parser")
            for tag, attr in (("link", "href"), ("script", "src")):
                for el in full.find_all(tag):
                    if tag == "link" and "stylesheet" not in (el.get("rel") or []):
                        continue
                    ref = el.get(attr)
                    if ref:
                        absu = urljoin(r.url, ref)
                        if urlparse(absu).netloc == base.netloc:
                            assets.setdefault(absu.split("#")[0], set()).add(url)
            for a in full.find_all(["a", "img"]):
                attr = "href" if a.name == "a" else "src"
                link = a.get(attr)
                if not link or link.startswith(("mailto:", "tel:", "javascript:", "#", "data:")):
                    continue
                absu = _norm(urljoin(r.url, link))
                pu = urlparse(absu)
                if pu.netloc != base.netloc:
                    continue
                if a.name == "img":
                    images.setdefault(absu, set()).add(url)
                elif not SKIP_EXT.search(pu.path) and not SKIP_QUERY.search(absu) and absu not in seen:
                    seen.add(absu)
                    queue.append(absu)
        pages[url] = rec
        if progress and len(pages) % 25 == 0:
            progress(f"crawled {len(pages)} pages ({len(queue)} queued)")
        time.sleep(delay)
    broken_images = {}
    if check_images:
        for img, refs in list(images.items())[:2000]:
            try:
                st = s.head(img, timeout=15, allow_redirects=True).status_code
                if st == 405:
                    st = s.get(img, timeout=15, stream=True).status_code
            except requests.RequestException:
                st = 0
            if st >= 400 or st == 0:
                broken_images[img] = {"status": st, "pages": sorted(refs)[:5]}
            time.sleep(delay / 4)
    style_issues = check_core_markup_styles(s, start)
    broken_assets = {}
    for asset, refs in list(assets.items())[:500]:
        try:
            st = s.head(asset, timeout=15, allow_redirects=True).status_code
            if st == 405:
                st = s.get(asset, timeout=15, stream=True).status_code
        except requests.RequestException:
            st = 0
        if st >= 400 or st == 0:
            broken_assets[asset] = {"status": st, "pages": sorted(refs)[:5]}
    return {"site": site.name, "url": site.url, "taken": timestamp(), "pages": pages,
            "images_checked": len(images), "broken_images": broken_images,
            "assets_checked": len(assets), "broken_assets": broken_assets, "style_issues": style_issues,
            "unvisited": len(queue)}


# Joomla 4+ core layouts rely on these classes. If a page uses one and none of its stylesheets
# defines it, the markup shows up unstyled (visible labels, stray icon glyphs, broken groups).
CORE_CLASSES = ["visually-hidden", "input-group", "form-check", "btn-secondary"]


def check_core_markup_styles(session, url: str) -> list[str]:
    from urllib.parse import urljoin, urlparse
    try:
        html = session.get(url, timeout=30).text
    except requests.RequestException:
        return []
    css = ""
    for href in re.findall(r'<link[^>]+rel="stylesheet"[^>]*href="([^"]+)"|<link[^>]+href="([^"]+)"[^>]*rel="stylesheet"', html):
        h = href[0] or href[1]
        absu = urljoin(url, h)
        if urlparse(absu).netloc == urlparse(url).netloc:
            try:
                css += session.get(absu, timeout=20).text
            except requests.RequestException:
                pass
    css += " ".join(re.findall(r"<style[^>]*>(.*?)</style>", html, re.S))
    issues = []
    for cls in CORE_CLASSES:
        if re.search(rf'class="[^"]*\b{cls}\b', html) and f".{cls}" not in css:
            issues.append(f"'{cls}' is used but no stylesheet defines it")
    # icon-* drawn with a font that no longer exists (J3 IcoMoon) and no Font Awesome override
    if re.search(r'class="[^"]*\bicon-[a-z]', html) and "IcoMoon" in css \
            and not re.search(r'icon-[^{]*::?before[^{]*\{[^}]*Font Awesome', css):
        issues.append("icon-* classes are drawn with the J3 IcoMoon font, which J4 removed (stray characters/boxes)")
    return issues


CHROME_PATHS = ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                "/Applications/Chromium.app/Contents/MacOS/Chromium", "/usr/bin/google-chrome", "/usr/bin/chromium"]


def screenshots(site: Site, label: str) -> list[Path]:
    """Desktop + narrow screenshots of the home page with headless Chrome, if installed."""
    import shutil
    import subprocess
    import time as _t
    chrome = next((c for c in CHROME_PATHS if Path(c).exists()), None) or shutil.which("google-chrome")
    if not chrome:
        return []
    out = []
    for name, size in (("desktop", "1300,1000"), ("narrow", "600,1000")):
        path = site.subdir("snapshots") / f"{label}-{name}.png"
        try:
            subprocess.run([chrome, "--headless=new", "--disable-gpu", "--hide-scrollbars", f"--window-size={size}",
                            f"--screenshot={path}", f"{site.url}/?jmig={int(_t.time())}"],
                           timeout=60, capture_output=True, check=False)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if path.exists():
            out.append(path)
    return out


def save(site: Site, snap: dict, label: str) -> Path:
    path = site.subdir("snapshots") / f"{label}.json"
    path.write_text(json.dumps(snap, indent=1, sort_keys=True))
    return path


def load(site: Site, label_or_path: str) -> dict:
    p = Path(label_or_path)
    if not p.exists():
        p = site.subdir("snapshots") / f"{label_or_path}.json"
    return json.loads(p.read_text())


def compare(a: dict, b: dict, text_drop: float = 0.4) -> list[str]:
    pa, pb = a["pages"], b["pages"]
    out: list[str] = [f"Compare {a['taken']} ({len(pa)} pages) → {b['taken']} ({len(pb)} pages)"]

    def section(title, rows):
        if rows:
            out.append(f"\n## {title} ({len(rows)})")
            out.extend(f"- {r}" for r in rows)

    # Joomla rewrites com_users links (login/registration/reset) between versions: same page, new URL
    moved = lambda u: "/component/users" in u or "option=com_users" in u  # noqa: E731
    section("Pages no longer found by the crawler", sorted(u for u in set(pa) - set(pb) if not moved(u)))
    section("New pages", sorted(set(pb) - set(pa)))
    status, titles, shrunk, errs, tags = [], [], [], [], []
    for url in sorted(set(pa) & set(pb)):
        x, y = pa[url], pb[url]
        if x.get("status") != y.get("status"):
            status.append(f"{url}: {x.get('status')} → {y.get('status')}")
        if x.get("title") != y.get("title") and y.get("status") == 200:
            titles.append(f"{url}: '{x.get('title')}' → '{y.get('title')}'")
        lx, ly = x.get("text_len") or 0, y.get("text_len") or 0
        if lx > 200 and ly < lx * (1 - text_drop):
            shrunk.append(f"{url}: text {lx} → {ly} chars")
    for url, y in sorted(pb.items()):
        if y.get("errors"):
            errs.append(f"{url}: {', '.join(y['errors'])}")
        new_tags = set(y.get("raw_tags") or []) - set(pa.get(url, {}).get("raw_tags") or [])
        if new_tags:
            tags.append(f"{url}: {', '.join(sorted(new_tags))}")
    section("Status changes", status)
    section("Title changes", titles)
    section(f"Pages that lost >{int(text_drop*100)}% of their text", shrunk)
    section("PHP errors / untranslated strings in the new snapshot", errs)
    section("Unprocessed plugin tags visible in page text", tags)
    section("Newly broken images", [f"{u} (HTTP {v['status']}) on {', '.join(v['pages'][:2])}"
                                    for u, v in sorted(b["broken_images"].items()) if u not in a["broken_images"]])
    old_assets = {k.split("?")[0] for k in a.get("broken_assets", {})}
    old_style = set(a.get("style_issues", []))
    section("Unstyled Joomla core markup on the home page",
            [i for i in b.get("style_issues", []) if i not in old_style])
    section("Newly broken CSS/JS", [f"{u} (HTTP {v['status']}) on {', '.join(v['pages'][:2])}"
                                    for u, v in sorted(b.get("broken_assets", {}).items())
                                    if u.split("?")[0] not in old_assets])
    if len(out) == 1:
        out.append("\nNo differences detected.")
    return out
