#!/usr/bin/env python3
"""Start a site's move to a Cassiopeia child template: scaffold site-migrations/<name>/ from the live site.

    pipenv run python site-migrations/tools/new_site.py <site> <child-template-name> [--out DIR]

<site> is a jmig site name (use the dev instance, e.g. mysite-dev). Reads the live site (read-only) and writes:

  site-migrations/<name>/migrate.py         SETTINGS pre-filled: old template, logo, module position map
                                             (unknown positions marked "TODO"), main menu, footer
  site-migrations/<name>/template/           templateDetails.xml (child of the site's own Cassiopeia, with its
                                             positions and options), media/css/user.css skeleton
  site-migrations/<name>/README.md          the site's record: findings and a checklist to fill in

It never overwrites an existing folder. Nothing on the site changes.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
from jmig.config import load_site  # noqa: E402
from jmig.remote import Remote  # noqa: E402

# Common Joomla 3 position names → Cassiopeia positions (anything else becomes "TODO")
KNOWN_POSITIONS = {
    "left": "sidebar-left", "position-8": "sidebar-left", "sidebar-left": "sidebar-left", "sidebar": "sidebar-left",
    "right": "sidebar-right", "position-7": "sidebar-right", "sidebar-right": "sidebar-right",
    "menu": "menu", "nav": "menu", "navigation": "menu", "mainmenu": "menu", "position-1": "menu",
    "search": "search", "position-0": "search",
    "breadcrumb": "breadcrumbs", "breadcrumbs": "breadcrumbs", "position-2": "breadcrumbs",
    "banner": "banner", "top": "below-top", "header": "below-top", "logo": "below-top", "topbar": "topbar",
    "position-3": "main-top", "bodytop": "main-top", "user1": "main-top", "content-top": "main-top",
    "position-4": "main-bottom", "bodybottom": "main-bottom", "content-bottom": "main-bottom",
    "bottom": "bottom-a", "bottom-a": "bottom-a", "user2": "bottom-a",
    "bottom-b": "bottom-b", "bottom-c": "bottom-b", "user3": "bottom-b",
    "footer": "footer", "footer-a": "footer", "footer-b": "footer", "footer-c": "footer", "copyright": "footer",
    "debug": "debug",
}

USER_CSS = """/* {name}: {site_title} on Cassiopeia (child template "{name}").
   Reproduces the former "{old}" design. Loaded by Cassiopeia after its own CSS.
   Tune against the live site:  pipenv run python site-migrations/tools/measure.py {site} <page>
                                pipenv run python site-migrations/{folder}/migrate.py {site} check
   site-migrations/example/template/media/css/user.css is a worked example. */

:root {{
  /* TODO: brand colours, fonts and column widths of the old design */
}}

/* ── Base: body font, colours, link style, headings ─────────────────────────────── */

/* ── Grid: width and column sizes (.wrapper-static .site-grid / .container-header) ─── */

/* ── Header: logo, header modules, the main menu bar (.container-header, .container-nav) ── */

/* ── Module boxes: Cassiopeia's "card" chrome in sidebars (.site-grid .card / .card-header) ── */

/* ── Breadcrumbs, forms & buttons, footer ──────────────────────────────────────── */
"""


def scaffold(site_name: str, name: str, out: Path) -> Path:
    if out.exists():
        raise SystemExit(f"{out} already exists; not overwriting")
    site = load_site(site_name)
    with Remote(site) as r:
        style = r.query("SELECT template, params FROM #__template_styles WHERE client_id = 0 AND home = '1'")[0]
        old = style["template"]
        params = json.loads(style["params"] or "{}") or {}
        logo = next((v for k, v in params.items() if "logo" in k.lower() and isinstance(v, str)
                     and re.search(r"\.(png|gif|jpe?g|svg|webp)", v, re.I)), "")
        index = r.read_text(f"templates/{old}/index.php") or ""
        tpl_positions = re.findall(r'<jdoc:include\s+type="modules?"[^>]*name="([\w-]+)"', index)
        mods = r.query("SELECT module, position FROM #__modules WHERE client_id = 0 AND published = 1")
        used = Counter(m["position"] for m in mods if m["position"])
        menu_pos = [m["position"] for m in mods if m["module"] == "mod_menu"]
        cass_xml = r.read_text("templates/cassiopeia/templateDetails.xml") or ""
        if not cass_xml:
            raise SystemExit("This site has no Cassiopeia yet (Joomla 3). Scaffold after its Joomla 4 stage: "
                             "the child's manifest is copied from the site's own Cassiopeia.")
        sitename = (r.joomla_config().get("sitename") or "").strip()
        jver = r.joomla_version()
    positions = {}
    for p in sorted(set(tpl_positions) | set(used)):
        positions[p] = KNOWN_POSITIONS.get(p.lower(), "TODO")
    menu_target = next((positions.get(p) for p in menu_pos if positions.get(p) == "menu"), None)
    folder = out.name

    # template/
    (out / "template/media/css").mkdir(parents=True)
    pos_xml = re.search(r"\s*<positions>.*?</positions>", cass_xml, re.S)
    cfg_xml = re.search(r"\s*<config>.*?</config>", cass_xml, re.S)
    (out / "template/templateDetails.xml").write_text(f"""<?xml version="1.0" encoding="UTF-8"?>
<extension type="template" client="site" method="upgrade">
	<name>{name}</name>
	<version>1.0.0</version>
	<creationDate>TODO</creationDate>
	<author>TODO</author>
	<description>{sitename} design as a child of Cassiopeia (source: migration-scripts/site-migrations/{folder}/template)</description>
	<inheritable>0</inheritable>
	<parent>cassiopeia</parent>
	<files>
		<filename>templateDetails.xml</filename>
		<folder>html</folder>
	</files>
	<media destination="templates/site/{name}" folder="media">
		<folder>css</folder>
	</media>{pos_xml.group(0) if pos_xml else ''}{cfg_xml.group(0) if cfg_xml else ''}
</extension>
""")
    (out / "template/html").mkdir()
    (out / "template/html/index.html").write_text("<!DOCTYPE html><title></title>\n")
    (out / "template/media/css/user.css").write_text(USER_CSS.format(
        name=name, site_title=sitename, old=old, site=site_name, folder=folder))

    # migrate.py
    pos_lines = []
    for p, target in positions.items():
        n = used.get(p, 0)
        note = f"  # {n} published module(s)" + ("  ← decide where these go" if target == "TODO" else "")
        pos_lines.append(f'        "{p}": "{target}",{note}')
    (out / "migrate.py").write_text(f'''#!/usr/bin/env python3
"""{sitename}: move from the Joomla 3 template "{old}" to the Cassiopeia child "{name}".

Scaffolded by site-migrations/tools/new_site.py from {site_name} (Joomla {jver}); the steps are shared
(site-migrations/tools/cassiopeia_child.py). Record and checklist: site-migrations/{folder}/README.md

    pipenv run python site-migrations/{folder}/migrate.py <site> build|deploy|switch|check [--apply]
"""
from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "tools"))
from cassiopeia_child import Migration  # noqa: E402

SETTINGS = {{
    "template": "{name}",
    "from_template": "{old}",
    "style_title": "{sitename} (Cassiopeia)",
    "style_params": {{                      # Cassiopeia options on the child's style
        "brand": "1",
        "logoFile": "{logo}",{'  # TODO: no logo found in the old template settings' if not logo else ''}
        "siteTitle": "",
        "siteDescription": "",
        "useFontScheme": "0",
        "colorName": "colors_standard",
        "fluidContainer": "0",
        "stickyHeader": "0",
        "backTop": "0",
    }},
    "positions": {{                         # old position → Cassiopeia position (every "TODO" needs a decision)
{chr(10).join(pos_lines)}
    }},
    "position_by_module": {{"mod_breadcrumbs": "breadcrumbs"}},
    "main_menu": {{"position": "menu", "layout": "cassiopeia:collapse-metismenu"}},{'  # TODO: no menu module mapped to "menu" yet' if not menu_target else ''}
    "footer_module": None,                  # e.g. {{"title": "Footer", "module": "mod_footer", "position": "footer", "showtitle": 0}}
    "verify_paths": [],                     # extra pages to re-check after file writes, e.g. ["contact"]
}}

MIGRATION = Migration(SETTINGS, HERE / "template")  # add contact_tabs_render=… if the site uses contact tabs (see site-migrations/example)

if __name__ == "__main__":
    if any(v == "TODO" for v in SETTINGS["positions"].values()):
        sys.exit("SETTINGS['positions'] still has TODO entries: decide where those modules go first")
    sys.exit(MIGRATION.main(__doc__))
''')

    # README.md
    todo = [p for p, t in positions.items() if t == "TODO"]
    (out / "README.md").write_text(f"""# {sitename}: move to a Cassiopeia child ("{name}")

Scaffolded from **{site_name}** (Joomla {jver}). Old template: **{old}**.

## Findings at scaffold time

* Logo setting: `{logo or 'none found'}`
* Old template positions: {', '.join(f'`{p}`' for p in sorted(set(tpl_positions))) or 'none found'}
* Positions with published modules: {', '.join(f'`{p}` ({n})' for p, n in used.most_common())}
* Positions still to decide: {', '.join(f'`{p}`' for p in todo) or 'none'}

## Checklist

- [ ] Set `JMIG_REFERENCE_URL` in `sites/{site_name}.env` (usually the production site) and capture the look:
      `pipenv run jmig {site_name} visual` and `site-migrations/tools/measure.py {site_name} <page>`.
- [ ] Decide every `TODO` position in `migrate.py`; check the logo and the main menu.
- [ ] Write `template/media/css/user.css` (and any `template/html/` overrides the design needs).
- [ ] `migrate.py {site_name} build` → install the zip once → `deploy --apply` → `switch` (dry run) → `switch --apply`.
- [ ] Tune with `deploy --apply` + `check` until there are no PROBLEMs, and the REVIEWs are understood.
- [ ] Record what was done and what still differs (below), then repeat on production.

## Record

TODO: what was done, in order, and what still differs from the reference and why. See site-migrations/example/README.md.
""")
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("site", help="jmig site name, e.g. mysite-dev")
    ap.add_argument("name", help="child template name, e.g. mysite (lowercase letters, digits, underscore)")
    ap.add_argument("--out", help="output folder (default: site-migrations/<site without -dev/-prod>)")
    a = ap.parse_args()
    if not re.fullmatch(r"[a-z][a-z0-9_]*", a.name):
        raise SystemExit("template name: lowercase letters, digits and underscores, starting with a letter")
    folder = Path(a.out) if a.out else ROOT / "site-migrations" / re.sub(r"-(dev|prod)$", "", a.site)
    out = scaffold(a.site, a.name, folder)
    print(f"scaffolded {out}")
    for p in sorted(out.rglob("*")):
        if p.is_file():
            print(f"  {p.relative_to(out)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
