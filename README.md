# Joomla 3 → 6 migration scripts

Upgrades Joomla sites in place from **Joomla 3 to Joomla 6**, by way of 3.10, 4.4 and 5.4. Every site has a **dev** and a
**prod** copy: each step is tried on dev first, then repeated on prod.

Joomla's own updater does the upgrades. These scripts back up the site first, fix what usually breaks, and check
afterwards that every page still works and looks the same.

## Quick start

```bash
pipenv install                                    # once
cp sites/site.env.example sites/mysite-dev.env      # one settings file per site, then fill it in
pipenv run jmig mysite-dev run                      # upgrade dev to the next Joomla version
pipenv run jmig mysite-prod run                     # then the same on prod
pipenv run jmig status                            # where every site stands
```

`run` does the work by itself. When Joomla needs a click from you, it says what to do and waits until it sees it done.
You can stop it at any time; running it again carries on where it left off.

## Migrating a site

1. **Upgrade dev** one version at a time: `jmig <site>-dev run` (4.4, then 5.4, then 6).
2. **Look at the report** each run produces, and fix anything it flags.
3. **Upgrade prod** the same way: `jmig <site>-prod run`. It refuses if prod differs from what dev tested.
4. **Optional, new template:** move the site to a Cassiopeia-based template that keeps its design. That's done per site,
   see [site-migrations/](site-migrations/README.md).
5. **On Joomla 6:** turn on automatic updates in Joomla's settings.
6. **Optional, Amazon S3:** send Akeeba backups to S3 and move uploaded media there with `js3`
   ([docs/s3.md](docs/s3.md)).

## What's in this folder

| Folder | What it is |
| --- | --- |
| `jmig/` | the migration tool (the same for every site) |
| `js3/` | Amazon S3 for Akeeba backups and the Media Manager ([docs/s3.md](docs/s3.md)) |
| `joomla/` | Joomla extensions the tools install (`plg_filesystem_js3`, the Media Manager's S3 adapter) |
| `sites/` | one settings file per site (passwords included, never committed) |
| `site-migrations/` | per-site template moves (shared tools + an anonymised example; your sites' own folders stay private) |
| `docs/` | the detailed documentation |
| `tests/` | automated tests and a practice Joomla site in Docker |
| `reports/` | everything the tools produce: logs, backups, screenshots (never committed) |

## More detail

* [Setting up a site](docs/configuration.md): every setting explained
* [The upgrade pipeline](docs/pipeline.md): each step of `run`, and the dev → prod runbook
* [Commands, fixes and database access](docs/commands.md): everything you can run by hand
* [Joomla and hosting gotchas](docs/gotchas.md): problems we hit and how they're handled
* [Moving a site to a new template, in detail](docs/template-moves.md)
* [Amazon S3 for backups and media (js3)](docs/s3.md)
* [Testing](docs/testing.md)
* [Example template move](site-migrations/example/README.md): a finished, anonymised example

## License

GPL-2.0-or-later (see [LICENSE](LICENSE)), the same license as Joomla, parts of which are included
(test fixtures and layout overrides based on Joomla's own).
