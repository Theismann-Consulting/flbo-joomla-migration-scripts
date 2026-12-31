# plg_filesystem_js3: Amazon S3 for Joomla's Media Manager (Joomla 4.4 – 6)

This is a fork of Akeeba Ltd's **Amazon S3 Filesystem** (`plg_filesystem_s3` 1.1.0, GPLv3 or later), the plugin
the Joomla Extensions Directory lists under "JED Archive". Akeeba has withdrawn the original repository, so the JED's
download link no longer works. The source here comes from a surviving mirror of that repository (`development` branch,
2023-12-13). The S3 client is Akeeba's `akeeba/s3` 2.6.1 (GPLv3 or later), bundled in `vendor/js3/s3/`.

`js3` builds and installs it (`pipenv run js3 build-plugin`, `js3 <site> media-plugin`). You can also install the
zip from `reports/js3/` by hand through System → Install → Extensions.

## Changes from the original

* **Runs on Joomla 6.** Joomla 6 removed `Joomla\CMS\Filesystem\*`, which the original imports. The fork uses
  `pathinfo()` and `is_dir()` instead.
* **No clash with Akeeba Backup.** The original runs its bundled S3 client under Akeeba Backup's class names
  (`Akeeba\Engine\Postproc\Connector\S3v4`), so with Akeeba Backup Pro installed, whichever copy loaded first won.
  The fork renames everything: the plugin is `js3` in the `filesystem` group, the namespace is
  `Js3\Plugin\Filesystem\Js3`, and the client is `Js3\Vendor\S3`, loaded by a small `vendor/autoload.php`.
* **Object ACL setting** (`acl`). `public-read` behaves as before. `none` sends no ACL, which is what buckets with
  ACLs disabled require (Object Ownership "Bucket owner enforced", the AWS default since April 2023). On such buckets
  S3 refuses every upload that carries `public-read`.
* **Bug fixes.** The custom region is read from `custom_region` (the original read a key named `$region`), and the
  protocol of a custom endpoint is detected by `://` (the original looked for `:\`).
* **No update server.** The original pointed at the withdrawn repository. Updates come from this repo.
* **Version** 2.0.0, minimum Joomla 4.4.

## Connection settings

The settings are stored in `#__extensions.params` as `{"connections": {"connections0": {…}}}`, one entry per
connection: `label`, `type` (`s3` | `cloudfront` | `custom`), `accesskey`, `secretkey`, `bucket`, `region`,
`custom_region`, `signature`, `pathaccess`, `directory`, `cdn_url`, `dualstack`, `storage_class`, `acl`, `caching`,
`cache_time`.

js3 always uses `type: cloudfront` with `cdn_url` set to the public URL of the bucket folder. That URL can be a
CloudFront distribution or the bucket's own URL. With plain `s3`, the plugin gives the editor signed URLs that expire
after an hour, which are no use inside articles. `cdn_url` corresponds to the connection's `directory`: the file
`<directory>/a/b.jpg` is served at `<cdn_url>/a/b.jpg`.

In the Media Manager the connection's adapter is `js3-<label>`, for example `joomlaImage://js3-s3/a/b.jpg`.
