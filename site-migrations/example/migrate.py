#!/usr/bin/env python3
"""Example: move from the Joomla 3 template "oldtemplate" to the Cassiopeia child "example".

the example's own settings; the steps are shared (site-migrations/tools/cassiopeia_child.py).
History, results and how to repeat this on production: site-migrations/example/README.md

    pipenv run python site-migrations/example/migrate.py <site> build            # install zip
    pipenv run python site-migrations/example/migrate.py <site> deploy [--apply]  # wait for install, then sync files
    pipenv run python site-migrations/example/migrate.py <site> switch [--apply]  # make it the site template
    pipenv run python site-migrations/example/migrate.py <site> check             # every page vs JMIG_REFERENCE_URL

Undo the switch: `pipenv run jmig <site> restore reports/<site>/changes/<ts>-example-template-switch.json --apply`.
"""
from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "tools"))
from cassiopeia_child import Migration  # noqa: E402

# ── Example-specific settings ────────────────────────────────────────────────────────────
SETTINGS = {
    "template": "example",                    # child template name (folder in templates/ and media/templates/site/)
    "from_template": "oldtemplate",   # the Joomla 3 template it replaces (stays installed for rollback)
    "style_title": "Example (Cassiopeia)",
    "style_params": {                      # Cassiopeia options on the child's style
        "brand": "1",
        "logoFile": "images/logo.png",
        "siteTitle": "",
        "siteDescription": "",
        "useFontScheme": "0",              # Open Sans is loaded by user.css
        "colorName": "colors_standard",
        "fluidContainer": "0",             # static width (user.css sets 940px)
        "stickyHeader": "0",
        "backTop": "0",
    },
    "positions": {                         # oldtemplate position → Cassiopeia position
        "top": "below-top",                # script title image, shown right of the logo (user.css)
        "menu": "menu",
        "left": "sidebar-left",
        "right": "sidebar-right",
        "bodytop": "main-top",
        "bodybottom": "main-bottom",
        "banner": "banner",
        "bottom-a": "bottom-a", "bottom-b": "bottom-b", "bottom-c": "bottom-b",
        "footer": "footer", "footer-a": "footer", "footer-b": "footer", "footer-c": "footer",
    },
    "position_by_module": {"mod_breadcrumbs": "breadcrumbs"},  # wins over the position map
    "main_menu": {"position": "menu", "layout": "cassiopeia:collapse-metismenu"},  # dropdowns + mobile hamburger
    "footer_module": {"title": "Footer", "module": "mod_footer", "position": "footer", "showtitle": 0},
    "verify_paths": ["contact"],           # pages re-checked after file writes, besides the home page
}

# Contact page: Bootstrap 5 tabs when the contact's display format is "tabs" (Joomla 4+ dropped that option).
CONTACT_TABS_RENDER = """
    <?php $jmigTabbed = ($tparams->get('presentation_style') === 'tabs'); $jmigTabId = 'example-contact-' . (int) $this->item->id; ?>
    <?php $jmigHeaded = array_values(array_filter($jmigSections, function ($s) { return $s[0] !== null; })); ?>
    <?php if ($jmigTabbed && count($jmigHeaded) > 1) : ?>
        <ul class="nav nav-tabs example-tabs" role="tablist" data-example-tabs="<?php echo $jmigTabId; ?>">
            <?php foreach ($jmigHeaded as $i => $s) : ?>
                <li class="nav-item" role="presentation"><a class="nav-link<?php echo $i === 0 ? ' active' : ''; ?>" role="tab"
                    href="#<?php echo $jmigTabId . '-' . $i; ?>"><?php echo Text::_($s[0]); ?></a></li>
            <?php endforeach; ?>
        </ul>
        <div class="tab-content example-tab-content" id="<?php echo $jmigTabId; ?>">
            <?php foreach ($jmigHeaded as $i => $s) : ?>
                <div class="tab-pane<?php echo $i === 0 ? ' active show' : ''; ?>" role="tabpanel" id="<?php echo $jmigTabId . '-' . $i; ?>"><?php echo $s[1]; ?></div>
            <?php endforeach; ?>
        </div>
        <?php foreach ($jmigSections as $s) : if ($s[0] === null) { echo $s[1]; } endforeach; ?>
        <script>
        document.querySelectorAll('[data-example-tabs]').forEach(function (nav) {
            nav.addEventListener('click', function (e) {
                var a = e.target.closest('a.nav-link');
                if (!a) { return; }
                e.preventDefault();
                nav.querySelectorAll('.nav-link').forEach(function (l) { l.classList.toggle('active', l === a); });
                document.querySelectorAll('#' + nav.getAttribute('data-example-tabs') + ' > .tab-pane').forEach(function (p) {
                    var on = '#' + p.id === a.getAttribute('href');
                    p.classList.toggle('active', on);
                    p.classList.toggle('show', on);
                });
            });
        });
        </script>
    <?php else : ?>
        <?php foreach ($jmigSections as $s) : ?>
            <?php $jmigH = isset($htag2) ? $htag2 : 'h3'; if ($s[0] !== null) { echo '<' . $jmigH . '>' . Text::_($s[0]) . '</' . $jmigH . '>'; } echo $s[1]; ?>
        <?php endforeach; ?>
    <?php endif; ?>
"""

MIGRATION = Migration(SETTINGS, HERE / "template", contact_tabs_render=CONTACT_TABS_RENDER)

if __name__ == "__main__":
    sys.exit(MIGRATION.main(__doc__))
