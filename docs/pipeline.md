# The upgrade pipeline (`jmig <site> run`)

```bash
pipenv run jmig mysite-dev run          # the next stage on dev: (3.x→3.10 if needed), 3.10→4.4, then 4.4→5.4, then 5.4→6
pipenv run jmig mysite-dev run --all    # keep going until Joomla 6 or something needs you
pipenv run jmig mysite-prod run         # the same stage on prod; refuses until dev has completed it
pipenv run jmig status                # every site: version, blockers, where each run stands
pipenv run jmig mysite-dev log -f       # follow the current run's log
pipenv run jmig mysite-dev runs         # this site's runs and where each one stopped
```

A run does everything that can be automated. Where Joomla needs a click, jmig prints what to do, sends a
macOS notification, and **watches until it sees the change**, so there's no "press Enter". Ctrl-C, a crash or a
stop for a decision are all safe: rerun the same command and it continues where it stopped
(`--restart` starts the stage over).

A site on Joomla 3.9 or older gets an extra first stage, **3.10**: the same steps, bringing it to 3.10.12
(required before Joomla 4). Its gate only stops on what blocks any update (paths, the database, `installation/`);
Joomla 4 readiness (PHP, extensions, templates) is listed and waits for the 4.4 stage. `heal_post` is skipped.

| Step | What happens | You do |
| --- | --- | --- |
| `preflight` | SFTP, database and HTTP checks | – |
| `backup_db` | SQL dump, verified table by table | – |
| `akeeba` | waits for a new *completed* backup in Akeeba's own records, checks the archive exists | click *Backup Now* |
| `akeeba_download` | copies the archive (all parts) to `reports/<site>/backups/akeeba/<stage>/`: resumable, checked, `chmod 600` | – |
| `snapshot_pre` | crawls the site; screenshots + structure of every page (the visual baseline) | – |
| `audit_pre` | full audit, including the PHP probe | – |
| `heal_pre` | applies the `JMIG_AUTO_HEAL` fixes the audit calls for, with undo records | – |
| `gate` | re-audit; heals again if needed; waits for the right PHP version; stops on blockers you haven't accepted | set PHP in the hosting panel / decide |
| `parity` | prod only: compares prod with dev's audit before dev's upgrade | – |
| `package` | downloads the right Joomla *Update package* from GitHub | – |
| `offline` | prod by default: site offline via `configuration.php` | – |
| `upgrade` | waits until it detects the new Joomla version | *Upload & Update* in Joomla Update |
| `update_log` | waits for Joomla to finish, then reads its update log. If Joomla stopped before finishing (an extension crashed it), shows Joomla's error, disables plugins calling removed functions and waits for the update to be run again. If the database update stopped partway, resumes it (`schema-resume`) and waits for the core files to be reinstalled | *Reinstall Joomla core files* (only then) |
| `post_cache` | clears cache/tmp | – |
| `heal_post` | copies the site's template to `<site>_<env>_updated` (e.g. `mysite_dev_updated`), repairs the copy for the new Joomla and makes it the active template, so the original stays installed and untouched (`template-compat`); turns off passwordless login | – |
| `db_fix` | waits until the core schema is current | *System → Database → Fix* (only if asked) |
| `audit_post` | post-upgrade audit | – |
| `online` | site back online | – |
| `snapshot_post` / `compare` | re-crawl and diff; on dev, a debug-mode diagnosis of broken pages | – |
| `visual` | every page vs before the upgrade (or `JMIG_REFERENCE_URL`): screenshots, visual diff, structure, JS errors. PROBLEM pages stop the run | review the report |
| `summary` | `summary.md` with every step, artifact and next step | – |

Accept a blocker with `--ack AREA[:TEXT]` (e.g. `--ack extensions:com_k2`). Each run's folder
`reports/<site>/runs/<stage>/` holds `run.log` (timestamped, secrets masked), `state.json`, `compare.txt` and `summary.md`.

## Runbook: dev first, then prod

Every stage is **rehearsed on dev, then repeated the same way on prod**. Nothing is copied from dev to prod.

1. `pipenv run jmig <name>-dev run`. Follow its prompts (backup click, PHP version, Joomla Update, and the
   reinstall/Fix steps if it asks).
2. Review the summary and the visual report. Fix anything it flags (`diagnose` helps), then rerun until the stage
   completes. Note any manual change you made in the admin, because prod needs the same.
3. `pipenv run jmig <name>-prod run`. Its `parity` step refuses to upgrade prod if prod has anything dev didn't
   rehearse (extensions, versions, template, Joomla version).
4. Repeat for the next stage. On Joomla 6, turn on **automated core updates** (System → Global Configuration →
   Joomla Update).

PHP is raised between stages in the hosting panel. The audit gives the window for each step: 7.2–8.3 for → 4.4,
8.1–8.4 for → 5.4, 8.3+ for → 6.
Requirements: <https://manual.joomla.org/docs/get-started/technical-requirements/>
