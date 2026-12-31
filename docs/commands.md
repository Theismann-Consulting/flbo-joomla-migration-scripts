# Commands, fixes and database access

| Command | What it does | Changes the site? |
| --- | --- | --- |
| `locate` | finds Joomla installs over SFTP | no |
| `audit [--probe-php] [--check-update-sites] [--label L]` | versions, PHP/DB requirements and the PHP window for the next step, utf8mb4, schema, extensions, templates & overrides, menus, modules, content plugin tags, users, update sites, API readiness, files | no (`--probe-php` uploads a one-time token-protected file and deletes it) |
| `parity [--label L]` | prod vs its dev twin's labelled audit | no |
| `snapshot [--label L]` / `compare A B` | crawl (status, text, PHP errors, untranslated strings, raw plugin tags, broken images/CSS/JS, unstyled markup, screenshots) and diff | no |
| `visual [--reference URL] [--label L]` | every page vs a baseline: screenshots, visual diff (moved content ignored), headings, forms, images, text, unstyled markup, JS errors → `reports/<site>/visual/<label>/report.html` | no |
| `diagnose [URL…]` | file and line of a broken page (Joomla debug mode for a few seconds, then restored; `--allow-prod` on prod) | briefly |
| `backup-db [--label L] [--all-tables]` | gzip'd SQL dump | no |
| `db-check` | tests the database route | no |
| `fix <name> [--apply] [--via api\|db]` | repairs (below) | **dry run unless `--apply`** |
| `restore <undo.json> [--apply] [--via api\|db]` | reverts a recorded change | dry run unless `--apply` |
| `cleanup` | removes jmig's temporary server files (DB bridge / PHP probe) | jmig's own files only |
| `run`, `runs`, `log`, `status` | the pipeline ([pipeline](pipeline.md)) | yes, step by step |

| Fix | Use when |
| --- | --- |
| `paths` | `tmp_path`/`log_path` in `configuration.php` don't exist (the most common cause of Joomla Update failures after a site move). Asks PHP for the real path; refuses to write a path that doesn't exist. |
| `clear-cache` | before every stage |
| `disable-ext --id N…` | an extension has no build for the next version |
| `remove-orphans [--id N…]` | extensions registered in the database whose files are gone (the admin can't remove these) |
| `disable-update-sites --unreachable \| --id N…` | dead update servers stall Joomla Update |
| `utf8mb4` | third-party tables not converted to utf8mb4 (Joomla's own *Database → Fix* only converts core tables) |
| `template-compat` | the site's Joomla 3 template on Joomla 4+ ([template-compat](commands.md#keeping-a-sites-own-template-working-template-compat)) |
| `disable-passwordless` | turn off Joomla 4's WebAuthn passwordless login (the "Web Authentication" button) |
| `schema-resume` | Joomla Update said "completed with errors" ([gotchas](gotchas.md)) |
| `removed-api` | *Call to undefined method …::isSite()/isAdmin()*: repairs those calls in third-party plugins, disables plugins calling other removed functions |
| `template-copy` | a site upgraded before template copies existed: move jmig's in-place template repairs into `<site>_<env>_updated` and restore the original |

Every fix that writes to the database needs an explicit route, `--via db` (or `--via api` where the Joomla 4+ API can
do it). Every applied change writes `reports/<site>/changes/<timestamp>-<fix>.json`, which `jmig <site> restore`
replays in reverse.

## Keeping a site's own template working (`template-compat`)

jmig keeps the site's own design: it makes the site's Joomla 3 template work and look the same on Joomla 4+. The repairs go
into a **copy** named `<site>_<env>_updated` (e.g. `mysite_dev_updated`). It gets copies of the template's styles
("… (updated)"), takes over the default style and menu assignments, and becomes the active template. The original
stays installed and untouched, so you can switch back in *System → Site Templates* at any time. Later stages repair the
copy in place. `JMIG_TEMPLATE_COPY=0` repairs the original instead. A copy is made only when something needs repairing.

**Sites upgraded before the copy existed** (their template was repaired in place):
`pipenv run jmig <site> fix template-copy --apply` copies the repaired template, makes the copy active, then puts
the original's files back exactly as they were before jmig (from the backups in its undo records) and removes the
files jmig added to it. Pages are re-checked; if any break, it all rolls back. The pipeline does the same by itself
at the next stage for a site still mid-migration.

What gets repaired:

* **Code repairs** for Joomla 4 API breaks (`$item->params` in menu layouts, `getCfg()`, `JRequest`, removed
  `behavior.*` calls, `general.css`), and jQuery loaded when the template's scripts need it.
* **`css/jmig-j4-compat.css`** styles Joomla 4's core markup (Bootstrap 5 classes, icons) in the template's
  Bootstrap 2 look. Article titles get the template's own `h2` style, and the breadcrumb uses Joomla 3's arrow.
* **Module chromes** (`html/layouts/chromes/*.php`): Joomla 3 module styles (`xhtml` and the template's `modChrome_*`)
  work again, so module titles and wrappers return.
* **Layouts**: a Joomla 3-style login form (no show-password toggle), and contact pages as tabs when their display
  format is "tabs" (generated from the installed core layout).

Every change must be stable on a second pass and parse on the server's own PHP before it's written. Afterwards the
home page and affected pages are re-checked, and **any breakage rolls the whole pass back automatically**. Generated files
carry a `jmig-generated` marker, and jmig never overwrites a file someone wrote by hand.

## Reaching the database (`JMIG_DB_VIA`)

| Value | Use when |
| --- | --- |
| `direct` | MySQL is reachable from your machine |
| `ssh` | the SSH account allows port forwarding (jmig forwards over its own SFTP connection) |
| `http` | **IONOS shared hosting**: SFTP-only accounts (rssh) and databases only reachable from the web server |

The `http` bridge is a random-named `jmig-bridge-*.php` in the web root that exists only while a jmig command
runs. Its protections:

* **Secret token:** it answers only POST requests carrying a 256-bit token. The file holds just the token's SHA-256
  hash, compared in constant time. Everything else gets a bare 404.
* **IP lock:** it only answers your computer's address as the server sees it (learned when it's deployed). A leaked
  token is useless from anywhere else. If your address changes mid-run, jmig redeploys automatically.
* **HTTPS only:** jmig refuses to use it over `http://` (localhost excepted, for the test site).
* **Database password stays on the server:** the bridge reads it from the site's own `configuration.php`.
* **Read-only by default, enforced by the database:** every read-only request runs in `START TRANSACTION READ ONLY`,
  so MySQL itself refuses writes. Only `SELECT`/`SHOW`/`DESCRIBE`/`EXPLAIN` are accepted, and never
  `INTO OUTFILE`/`DUMPFILE` or `LOAD_FILE`.
* **Writable only while writing:** a fix that writes gets a read-write bridge, which is swapped back to read-only when
  the fix, pipeline step or schema resume ends (or after a minute without writes).
* **Short-lived:** it's removed when the command ends (normal finish, error, Ctrl-C, terminal closed or `kill`), and
  jmig verifies the web root is clean. After a hard crash it stops answering once its expiry passes, and the next
  jmig command removes it (`jmig <site> cleanup` does that on demand).

