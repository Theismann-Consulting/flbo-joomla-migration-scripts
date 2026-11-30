# Moving a site to a new template

The upgrade keeps each site's **old** template working. This folder is for the optional next step: moving a site
to a template built on Cassiopeia (Joomla's standard template) while **keeping its design**. Every site looks
different, so each one gets its own folder here.

A finished, anonymised example is in [example/](example/README.md). Your own sites' folders are git-ignored,
so their designs and records stay private.

## Steps

Do this on the site's **dev** copy, after its Joomla 4 upgrade.

1. **Point dev at the real site.** In `sites/<site>-dev.env`, set `JMIG_REFERENCE_URL` to the production URL.
2. **Create the site's folder** from the live site:

   ```bash
   pipenv run python site-migrations/tools/new_site.py <site>-dev <templatename>
   ```

   Decide anything it marks `TODO` in `site-migrations/<site>/migrate.py` (usually where some modules should go).
3. **Write the design** in `site-migrations/<site>/template/media/css/user.css`.
4. **Install and switch:**

   ```bash
   pipenv run python site-migrations/<site>/migrate.py <site>-dev build            # makes the install file
   pipenv run python site-migrations/<site>/migrate.py <site>-dev deploy --apply   # install it once in Joomla
   pipenv run python site-migrations/<site>/migrate.py <site>-dev switch --apply   # use it on the site
   ```

5. **Compare with the real site, adjust, repeat:**

   ```bash
   pipenv run python site-migrations/<site>/migrate.py <site>-dev check            # every page vs production
   ```

6. **Do the same on prod** once prod has been upgraded.

Everything can be undone, and the old template stays installed.

## More detail

* [Moving a site in detail](../docs/template-moves.md): every step, the tools, undo, and the lessons from the first migration
