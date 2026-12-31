# Setting up a site

```bash
cp sites/site.env.example sites/<site>.env && chmod 600 sites/<site>.env
$EDITOR sites/<site>.env                    # URL, SFTP, role; see the table below
pipenv run jmig <site> locate               # find the Joomla folder → JMIG_WEB_ROOT
pipenv run jmig <site> db-check             # prove the database route works
pipenv run jmig <site> audit --probe-php    # first look at the site
```

Site names follow `<name>-dev` / `<name>-prod` (e.g. `mysite-dev`, `mysite-prod`). Settings are read from
`sites/<site>.env` first, then from the environment (including an optional root `.env`, which
`pipenv run` loads). Leave a secret blank to be prompted for it. jmig warns if a site file with
credentials is readable by others.

| Setting | Meaning |
| --- | --- |
| `JMIG_SITE_URL` | Public URL of the site. **Required.** |
| `JMIG_ROLE` | `dev` or `prod`; defaults from the name (`-prod` → prod). |
| `JMIG_DEV_SITE` | prod only: the dev site that rehearses each stage first (defaults to `<name>-dev`). |
| `JMIG_REFERENCE_URL` | Optional: compare every page with this site (same paths) instead of the site's own pre-upgrade pages. Used for dev vs production. |
| `JMIG_SFTP_HOST`, `JMIG_SFTP_PORT`, `JMIG_SFTP_USER`, `JMIG_SFTP_PASSWORD` | SFTP access. Host keys are confirmed once and kept in `.jmig_known_hosts`. |
| `JMIG_WEB_ROOT` | Joomla's folder as seen over SFTP (find it with `locate`). |
| `JMIG_SERVER_ROOT` | Absolute path that SFTP `/` maps to. Usually derived automatically from `configuration.php`. |
| `JMIG_DB_VIA` | How to reach MySQL: `direct` (default), `ssh` (port forward over SFTP) or `http` (temporary bridge, see [database access](commands.md#reaching-the-database-jmig_db_via)). |
| `JMIG_DB_HOST`, `_PORT`, `_USER`, `_PASSWORD`, `_NAME`, `_PREFIX` | Optional overrides. By default these are read from the remote `configuration.php`, in memory only. |
| `JMIG_BRIDGE_TTL` | Self-expiry of the HTTP bridge in seconds (default 600; jmig renews it during long runs). |
| `JMIG_BRIDGE_IP_LOCK` | `1` (default): the HTTP bridge only answers your IP as the server sees it. Set `0` only if the host's proxy changes it between requests. |
| `JMIG_API_TOKEN` | Joomla 4+ Web Services API token, for fixes run with `--via api`. |
| `JMIG_AUTO_HEAL` | Fixes the pipeline applies by itself ([commands](commands.md)): `paths, cache, update-sites, utf8mb4, removed-api, schema-resume, template-compat, no-passwordless`, optionally `orphans, disable-incompatible`. |
| `JMIG_TEMPLATE_COPY` | `1` (default): `template-compat` repairs a copy of the template, `<site>_<env>_updated`, with copies of its styles, and moves the default style and menu assignments to it. `0`: repair the original in place. |
| `JMIG_ACK` | Blockers you accept: `area` or `area:text`, comma-separated (same as `--ack`). |
| `JMIG_AKEEBA_DOWNLOAD` | `1` (default): copy each new Akeeba archive to this machine. |
| `JMIG_AKEEBA_FRONTEND_URL` | Optional: Akeeba's front-end backup URL (with its secret), so jmig starts the backup itself. |
| `JMIG_SKIP_AKEEBA` | `1`: no Akeeba step; only jmig's DB dump protects the stage. |
| `JMIG_OFFLINE_DURING_UPGRADE` | Put the site offline during Joomla Update (default: on for prod, off for dev). |
| `JMIG_NOTIFY` | `0` disables macOS notifications. |
