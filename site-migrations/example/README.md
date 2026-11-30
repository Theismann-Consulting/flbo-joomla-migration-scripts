# Example: an old Joomla 3 template moved to a Cassiopeia child

A worked example, anonymised from a real migration: the site's former two-sidebar Bootstrap 2 design rebuilt on
Cassiopeia. That site's page-by-page check against production came out with no broken pages, and the only remaining
differences were Joomla 4's own changes.

* `migrate.py`: the site's `SETTINGS` (module position map, template options, main menu, footer) and contact tabs
* `template/media/css/user.css`: the design, with the measured fixes for Cassiopeia's defaults
* `template/html/`: a compact login form (no show-password toggle) and a "© site name year" footer

Start your own site with `site-migrations/tools/new_site.py` (see [../README.md](../README.md)) and use this as a reference.
