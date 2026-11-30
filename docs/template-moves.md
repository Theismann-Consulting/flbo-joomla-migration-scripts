# Moving a site to a new template (in detail)

The short version is in [site-migrations/README.md](../site-migrations/README.md).

jmig keeps each site's **existing** template working through every Joomla upgrade (`template-compat`).
Moving a site to a **new** template is design work that's different for every site, so it lives in
`site-migrations/` rather than in jmig. Each site gets its own folder. The shared steps live in `tools/`.

```text
site-migrations/
  tools/
    cassiopeia_child.py   shared steps: build | deploy | switch | check (used by every site script)
    new_site.py           scaffolds a new site folder from the live site
    measure.py            measures page elements on the site vs its reference, side by side
  example/                finished, anonymised example
    migrate.py            the example's SETTINGS (+ contact tabs); runs the shared steps
    template/             the child template as code: templateDetails.xml, media/css/user.css, html/
    README.md             what the example shows
  <your sites>/           your own sites' folders: git-ignored, never published
```

Everything here uses jmig as a library for the safety parts: SFTP and the DB bridge, undo records
(`jmig <site> restore …`), the PHP syntax check on the server, page re-checks with automatic rollback, and the
page-by-page `visual` comparison.

## Moving a new site

Do this on the site's **dev** instance, **after its Joomla 4 stage**, since the child's manifest is copied from the
site's own Cassiopeia. Production should still be the reference.

1. **Reference:** in `sites/<site>-dev.env` set `JMIG_REFERENCE_URL` to the site it should look like (production).
2. **Scaffold:**

   ```bash
   pipenv run python site-migrations/tools/new_site.py <site>-dev <templatename>
   ```

   This writes `site-migrations/<site>/`:
   * `migrate.py` with `SETTINGS` pre-filled: old template, logo, and every position mapped to Cassiopeia.
     Positions it can't place are `TODO`, and the script refuses to run until you decide them.
   * `template/`: a manifest with Cassiopeia's positions and options, plus a `user.css` skeleton.
   * `README.md`: what it found, and the checklist.
3. **Design:** write `template/media/css/user.css` (and `template/html/` overrides if the design needs them,
   e.g. a login form or contact tabs; the example has both). Get exact values from the old template's CSS and from:

   ```bash
   pipenv run python site-migrations/tools/measure.py <site>-dev <page> [--el name=selector …]
   ```
   `=` identical, `≈` same position and size through different CSS (fine), `≠` looks different.
4. **Install and switch:**

   ```bash
   pipenv run python site-migrations/<site>/migrate.py <site>-dev build            # zip
   pipenv run python site-migrations/<site>/migrate.py <site>-dev deploy --apply   # waits for the one-click install
   pipenv run python site-migrations/<site>/migrate.py <site>-dev switch           # dry run: review it
   pipenv run python site-migrations/<site>/migrate.py <site>-dev switch --apply   # make it the site template
   ```
5. **Tune until it matches:** edit `user.css`, then `deploy --apply` (writes only changed files, re-checks pages,
   rolls back on breakage), then `check` (every page vs the reference, HTML report with side-by-sides). Repeat until
   there are no PROBLEMs and every REVIEW is understood.
6. **Record** in the site's `README.md` what was done and what still differs, and why.
7. **Production:** after production's own jmig stages, run steps 4 and 5 against `<site>-prod`. Use the production
   site's pre-move pages as the baseline (no `JMIG_REFERENCE_URL` on prod), or compare with dev.

**Undo a switch:** `pipenv run jmig <site> restore reports/<site>/changes/<ts>-<templatename>-template-switch.json --apply`.
The old template stays installed. The child's files are undone the same way (`…-template-files.json`).

## Lessons from the first migration that will apply to other sites

* **Measure, don't guess.** `measure.py` against the reference found every remaining difference precisely (12px here,
  4px there), and nearly all were Cassiopeia defaults. Copy the old template's real values into `user.css`.
* Cassiopeia defaults that usually need overriding, all in the example's [`user.css`](../site-migrations/example/template/media/css/user.css):
  * header gradient and layout;
  * the 1em gaps above `<main>` and the first sidebar card;
  * card chrome on sidebar modules;
  * `.breadcrumb.px-3.py-2` (`!important` utilities);
  * menu item padding on `<li>`;
  * link underlines;
  * `box-sizing` on content images;
  * the sticky footer;
  * `h4`–`h6` sizes;
  * paragraph and list spacing.
* Joomla 4 renders article titles as `<h1>` where Joomla 3 used `<h2>`: give them the old `h2` look.
* Expected differences that can't be removed: Joomla 4 has no print/email icons, and core user pages
  (registration/reset/remind) were redesigned.
* Ask a person to look too: some differences (a footer pinned to the bottom of the window) are blank space the
  checker ignores.
