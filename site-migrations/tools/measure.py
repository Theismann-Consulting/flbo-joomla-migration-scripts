#!/usr/bin/env python3
"""Measure page elements on a site and on its reference site, side by side (for tuning a new template).

    pipenv run python site-migrations/tools/measure.py <site> <page path> [--el name=css-selector ...] [--width 1300]

<site> is a jmig site name; the reference is its JMIG_REFERENCE_URL. Each --el is matched on both sites
(comma-separated selectors are allowed, so one name can cover the old and the new template's markup).
Without --el, a default set of common Joomla elements is measured. Needs Google Chrome or Chromium.

Marks: "=" identical, "≈" same position and size reached through different CSS (fine), "≠" looks different.

Example:
    pipenv run python site-migrations/tools/measure.py mysite-dev /index.php/about-us \\
        --el "menu=.navigation, .container-nav" --el "sidebar_title=#left-content h3, .container-sidebar-left .card-header"
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))  # repo root, for `import jmig`
from jmig.config import load_site  # noqa: E402
from jmig.visual import chrome  # noqa: E402

# Each entry lists selectors for Joomla 3 templates (Protostar/Bootstrap 2 and similar) and for Cassiopeia;
# the first visible match is measured. Templates with their own markup: pass --el name=selector.
DEFAULTS = {
    "menu_bar": ".navigation, .navbar, nav[role=navigation], .container-nav",
    "breadcrumb": ".breadcrumb",
    "sidebar_left_title": "#left-content h3, #sidebar h3, .sidebar-nav h3, [class*=span3]:first-child h3, "
                          ".container-sidebar-left .card-header",
    "sidebar_left_item": "#left-content .nav > li > a, #sidebar .nav > li > a, .sidebar-nav .nav > li > a, "
                         ".container-sidebar-left .mod-menu > li > a",
    "sidebar_right_title": "#right-content h3, #aside h3, .container-sidebar-right .card-header",
    "article": ".item-page, .com-content-article",
    "article_title": ".item-page h1, .item-page h2, .com-content-article h1",
    "first_paragraph": ".item-page p, .com-content-article p",
    "iframe": "iframe",
    "footer": "footer, .footer, .container-footer",
}
PROPS = ("y", "x", "w", "h", "margin", "padding", "fontSize", "lineHeight")


def measure(page_url: str, base: str, els: dict[str, str], width: int) -> dict:
    html = requests.get(page_url, timeout=60).text.replace("<head>", f'<head><base href="{base}">', 1)
    spec = json.dumps(els)
    probe = f"""<script>window.addEventListener('load',function(){{setTimeout(function(){{
var spec={spec},out={{}};
Object.keys(spec).forEach(function(k){{
  var e=Array.from(document.querySelectorAll(spec[k])).filter(function(x){{return x.getBoundingClientRect().height>0;}})[0];
  if(!e){{out[k]=null;return;}}
  var r=e.getBoundingClientRect(),c=getComputedStyle(e);
  out[k]={{y:Math.round(r.top),x:Math.round(r.left),w:Math.round(r.width),h:Math.round(r.height),margin:c.margin,padding:c.padding,
          fontSize:c.fontSize,lineHeight:c.lineHeight}};
}});
console.log('JMIGMEASURE '+btoa(unescape(encodeURIComponent(JSON.stringify(out)))));}},1500);}});</script>"""
    with tempfile.NamedTemporaryFile("w", suffix=".html", delete=False) as fh:
        fh.write(html.replace("</body>", probe + "</body>"))
    p = subprocess.run([chrome(), "--headless=new", "--disable-gpu", "--enable-logging=stderr", "--v=0",
                        "--virtual-time-budget=6000", f"--window-size={width},1000", "--dump-dom", "file://" + fh.name],
                       capture_output=True, text=True, timeout=120)
    m = re.search(r"JMIGMEASURE ([A-Za-z0-9+/=]+)", p.stderr)
    if not m:
        raise SystemExit(f"no measurement from Chrome for {page_url}")
    import base64
    return json.loads(base64.b64decode(m.group(1)).decode())


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("site")
    ap.add_argument("path")
    ap.add_argument("--el", action="append", default=[], help="name=css selector(s)")
    ap.add_argument("--width", type=int, default=1300)
    a = ap.parse_args()
    if not chrome():
        raise SystemExit("needs Google Chrome or Chromium")
    site = load_site(a.site)
    ref = (site.get("JMIG_REFERENCE_URL") or "").rstrip("/")
    if not ref:
        raise SystemExit(f"set JMIG_REFERENCE_URL in sites/{a.site}.env")
    els = dict(e.split("=", 1) for e in a.el) if a.el else DEFAULTS
    path = "/" + a.path.lstrip("/")
    results = {name: measure(url + path, url + "/", els, a.width) for name, url in (("reference", ref), ("site", site.url))}
    print(f"{'element':22} {'':10} " + " ".join(f"{p:>10}" for p in PROPS[:4]) + "  margin / padding / font")
    for k in els:
        for who in ("reference", "site"):
            v = results[who].get(k)
            if v is None:
                print(f"{k:22} {who:10} (not found)")
                continue
            ref_v = results["reference"].get(k) or {}
            geo_same = all(ref_v.get(p) == v[p] for p in ("y", "x", "w", "h"))
            css_same = all(ref_v.get(p) == v[p] for p in PROPS)
            # "=" identical; "≈" same position/size reached through different CSS; "≠" looks different
            mark = " " if who == "reference" else ("=" if css_same else "≈" if geo_same else "≠")
            print(f"{k:22} {who:10} " + " ".join(f"{v[p]:>10}" for p in PROPS[:4])
                  + f"  {v['margin']} / {v['padding']} / {v['fontSize']} {v['lineHeight']} {mark}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
