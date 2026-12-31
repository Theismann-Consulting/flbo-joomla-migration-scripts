"""Akeeba Backup: install Professional and send a profile's backups to Amazon S3.

All reads and writes of the backup profile go through Akeeba's own engine on the server
(Platform::load_configuration / save_configuration), so Akeeba encrypts the settings with
the site's own key exactly as its Configuration page would.
"""
from __future__ import annotations

import hashlib
import json
import re
import xml.etree.ElementTree as ET
from pathlib import Path

import requests

from jmig.config import Site, timestamp
from jmig.remote import Remote

from . import bucket as B
from . import joomla as J
from . import settings as S

UPDATE_XML = "https://cdn.akeeba.com/updates/pkgakeebabackuppro.xml"

# Akeeba engine keys (Core/02.advanced.json + Postproc/amazons3.json of Akeeba Backup Pro 9/10)
S3_REGIONS = {"us-east-1", "us-east-2", "us-west-1", "us-west-2", "ca-central-1", "eu-central-1", "eu-central-2",
              "eu-north-1", "eu-south-1", "eu-south-2", "eu-west-1", "eu-west-2", "eu-west-3", "ap-east-1",
              "ap-northeast-1", "ap-northeast-2", "ap-northeast-3", "ap-south-1", "ap-south-2", "ap-southeast-1",
              "ap-southeast-2", "ap-southeast-3", "ap-southeast-4", "sa-east-1", "me-central-1", "me-south-1",
              "af-south-1", "cn-north-1", "cn-northwest-1", "us-gov-east-1", "us-gov-west-1"}
SECRET_OPTION = "engine.postproc.amazons3.secretkey"

ENGINE = r"""
    require_once JPATH_ADMINISTRATOR . '/components/com_akeebabackup/version.php';
    $o = new class { use \Akeeba\Component\AkeebaBackup\Administrator\Mixin\AkeebaEngineTrait; };
    $o->loadAkeebaEngine();
    $platform = \Akeeba\Engine\Platform::getInstance();
"""

STATUS = r"""
    if (!is_dir(JPATH_ADMINISTRATOR . '/components/com_akeebabackup')) js3_out(['installed' => false]);
""" + ENGINE + r"""
    $profiles = $db->setQuery('SELECT id, description FROM #__akeebabackup_profiles ORDER BY id')->loadAssocList();
    $out = [];
    foreach ($profiles as $pr) {
        $platform->load_configuration((int) $pr['id']);
        $c = \Akeeba\Engine\Factory::getConfiguration();
        $vals = [];
        foreach ($IN['keys'] as $k) $vals[$k] = $c->get($k, null, false);
        $vals[$IN['secret']] = $c->get($IN['secret'], '', false) !== '' ? '(set)' : '';
        $out[] = ['id' => (int) $pr['id'], 'description' => $pr['description'], 'values' => $vals];
    }
    $backups = $db->setQuery('SELECT id, profile_id, status, archivename, remote_filename, filesexist, backupstart
        FROM #__akeebabackup_backups ORDER BY id DESC', 0, 5)->loadAssocList();
    $params = \Joomla\CMS\Component\ComponentHelper::getParams('com_akeebabackup');
    js3_out(['installed' => true, 'pro' => AKEEBABACKUP_PRO === '1' || AKEEBABACKUP_PRO === 1,
             'version' => AKEEBABACKUP_VERSION, 'joomla' => JVERSION,
             's3_engine' => is_file(AKEEBAROOT . '/Postproc/Amazons3.php'),
             'dlid_set' => trim((string) $params->get('update_dlid', '')) !== '',
             'profiles' => $out, 'backups' => $backups]);
"""

CONFIGURE = ENGINE + r"""
    if (!is_file(AKEEBAROOT . '/Postproc/Amazons3.php'))
        throw new \RuntimeException('this Akeeba Backup has no Amazon S3 engine (Core edition?)');
    $profile = (int) $IN['profile'];
    $exists = (int) $db->setQuery('SELECT COUNT(*) FROM #__akeebabackup_profiles WHERE id = ' . $profile)->loadResult();
    if (!$exists) throw new \RuntimeException('Akeeba has no backup profile #' . $profile);
    $platform->load_configuration($profile);
    $c = \Akeeba\Engine\Factory::getConfiguration();
    $old = [];
    foreach (array_keys($IN['set']) as $k) $old[$k] = $c->get($k, null, false);
    $now = null;
    if (!empty($IN['apply'])) {
        $protected = $c->getProtectedKeys();
        $c->setProtectedKeys([]);
        foreach ($IN['set'] as $k => $v) $c->set($k, $v);
        $c->setProtectedKeys($protected);
        if ($platform->save_configuration($profile) === false) throw new \RuntimeException('Akeeba did not save the profile');
        $platform->load_configuration($profile);
        $c = \Akeeba\Engine\Factory::getConfiguration();
        $now = [];
        foreach (array_keys($IN['set']) as $k) $now[$k] = $c->get($k, null, false);
    }
    js3_out(['old' => $old, 'now' => $now]);
"""

SET_DLID = r"""
    $id = (int) $db->setQuery("SELECT extension_id FROM #__extensions WHERE type = 'component' AND element = 'com_akeebabackup'")->loadResult();
    if (!$id) throw new \RuntimeException('com_akeebabackup is not installed');
    $t = new \Joomla\CMS\Table\Extension($db);
    $t->load($id);
    $p = new \Joomla\Registry\Registry($t->params);
    $p->set('update_dlid', $IN['dlid']);
    $t->params = $p->toString();
    if (!$t->store()) throw new \RuntimeException('could not save the Download ID');
    // Akeeba sends the Download ID with its update requests through the update site's extra_query
    $q = $db->getQuery(true)->update('#__update_sites')->set($db->quoteName('extra_query') . ' = ' . $db->quote('dlid=' . $IN['dlid']))
        ->where($db->quoteName('location') . ' LIKE ' . $db->quote('%akeeba.com%'))
        ->where($db->quoteName('location') . ' LIKE ' . $db->quote('%akeebabackup%'));
    $db->setQuery($q)->execute();
    js3_out(['update_sites' => $db->getAffectedRows()]);
"""

STATUS_KEYS = ["akeeba.advanced.postproc_engine", "engine.postproc.amazons3.bucket",
               "engine.postproc.amazons3.directory", "engine.postproc.amazons3.region",
               "engine.postproc.amazons3.accesskey", "engine.postproc.common.delete_after",
               "engine.postproc.common.after_part"]


def status(remote: Remote) -> dict:
    return J.run(remote, STATUS, {"keys": STATUS_KEYS, "secret": SECRET_OPTION})


def desired_settings(site: Site) -> dict:
    b = S.backup(site)
    c = S.creds(site, "BACKUP")
    region_known = b["region"] in S3_REGIONS
    return {
        "akeeba.advanced.postproc_engine": "amazons3",
        "engine.postproc.common.after_part": int(b["each_part"]),
        "engine.postproc.common.delete_after": int(b["delete_local"]),
        "engine.postproc.common.abort_on_fail": int(b["abort_on_fail"]),
        "engine.postproc.amazons3.accesskey": c.access_key,
        SECRET_OPTION: c.secret_key,
        "engine.postproc.amazons3.usessl": 1,
        "engine.postproc.amazons3.dualstack": 1,
        "engine.postproc.amazons3.bucket": b["bucket"],
        "engine.postproc.amazons3.signature": "v4",
        "engine.postproc.amazons3.region": b["region"] if region_known else "",
        "engine.postproc.amazons3.custom_region": "" if region_known else b["region"],
        "engine.postproc.amazons3.pathaccess": 0,  # virtual hosting (Amazon's recommended access)
        "engine.postproc.amazons3.directory": b["directory"],
        "engine.postproc.amazons3.customendpoint": "",
    }


def _show(key: str, val) -> str:
    if key == SECRET_OPTION:
        return "(set)" if val else "(empty)"
    return json.dumps(val)


def configure_s3(remote: Remote, site: Site, apply: bool, log=print) -> Path | None:
    want = desired_settings(site)
    profile = S.backup(site)["profile"]
    res = J.run(remote, CONFIGURE, {"profile": profile, "set": want, "apply": False})
    changes = {k: v for k, v in want.items() if str(res["old"].get(k)) != str(v)}
    tag = "APPLY " if apply else "DRYRUN"
    if not changes:
        log(f"Akeeba profile #{profile} already sends backups to s3://{want['engine.postproc.amazons3.bucket']}"
            f"{want['engine.postproc.amazons3.directory']}")
        return None
    for k, v in changes.items():
        log(f"{tag} profile #{profile} {k}: {_show(k, res['old'].get(k))} → {_show(k, v)}")
    if not apply:
        return None
    B.require_safe(site, "BACKUP", log)
    res = J.run(remote, CONFIGURE, {"profile": profile, "set": changes, "apply": True})
    off = [k for k, v in changes.items() if str(res["now"].get(k)) != str(v)]
    undo = _save_undo(site, "akeeba-s3", {"kind": "akeeba_config", "profile": profile, "old": res["old"]})
    if off:
        raise SystemExit(f"Akeeba saved the profile but these settings didn't stick: {', '.join(off)}. "
                         f"Undo with: pipenv run js3 {site.name} restore {undo} --apply")
    log(f"Akeeba profile #{profile} now uploads each backup to Amazon S3. Undo record: {undo}")
    return undo


def restore_config(remote: Remote, rec: dict, apply: bool, log=print) -> None:
    for k, v in rec["old"].items():
        log(f"{'APPLY ' if apply else 'DRYRUN'} profile #{rec['profile']} {k} ← {_show(k, v)}")
    if apply:
        old = {k: ("" if v is None else v) for k, v in rec["old"].items()}
        J.run(remote, CONFIGURE, {"profile": rec["profile"], "set": old, "apply": True})


def _save_undo(site: Site, name: str, rec: dict) -> Path:
    p = site.subdir("changes") / f"{timestamp()}-js3-{name}.json"
    p.write_text(json.dumps({"site": site.name, "fix": f"js3-{name}", "ops": [], "js3": rec}, indent=2, default=str))
    p.chmod(0o600)  # may hold the previous S3 secret key
    return p


# ── Akeeba Backup Professional package ───────────────────────────────────────
def _platform_ok(pattern: str, jversion: str) -> bool:
    return re.match(r"^(?:%s)" % pattern, jversion) is not None


def pro_release(jversion: str) -> dict:
    """The newest Akeeba Backup Pro release whose targetplatform matches this Joomla version."""
    xml = requests.get(UPDATE_XML, timeout=60, headers={"User-Agent": "js3/1.0"})
    xml.raise_for_status()
    best = None
    for u in ET.fromstring(xml.content).iter("update"):
        tp = u.find("targetplatform")
        if tp is None or tp.get("name") != "joomla" or not _platform_ok(tp.get("version", ""), jversion):
            continue
        rel = {"version": u.findtext("version"), "url": u.findtext("downloads/downloadurl"),
               "sha512": (u.findtext("sha512") or "").lower(), "length": int(u.findtext("length") or 0)}
        if best is None or _vkey(rel["version"]) > _vkey(best["version"]):
            best = rel
    if not best:
        raise SystemExit(f"Akeeba publishes no Professional release for Joomla {jversion} ({UPDATE_XML})")
    return best


def _vkey(v: str) -> tuple:
    return tuple(int(x) if x.isdigit() else 0 for x in re.split(r"[.-]", v or "0"))


def download_pro(site: Site, rel: dict, log=print) -> Path:
    """Download the Pro package with the Download ID and check it against Akeeba's published SHA-512."""
    dest = site.subdir("js3") / f"pkg_akeebabackup-{rel['version']}-pro.zip"
    if dest.exists() and hashlib.sha512(dest.read_bytes()).hexdigest() == rel["sha512"]:
        log(f"using the already downloaded {dest.name} (checksum OK)")
        return dest
    dlid = S.secret(site, "JS3_AKEEBA_DLID", "Akeeba Download ID")
    if not re.fullmatch(r"[0-9a-fA-F]{32}|\d+:[0-9a-fA-F]{32}", dlid):
        raise SystemExit("JS3_AKEEBA_DLID doesn't look like an Akeeba Download ID (32 hex characters, "
                         "or <number>:<32 hex> for a sub-account). Copy it from akeeba.com → My Download ID.")
    log(f"downloading Akeeba Backup Professional {rel['version']}…")
    r = requests.get(rel["url"], params={"dlid": dlid}, timeout=300, headers={"User-Agent": "js3/1.0"})
    data = r.content
    if r.status_code != 200 or hashlib.sha512(data).hexdigest() != rel["sha512"]:
        hint = "the Download ID is wrong or the subscription has expired" if data[:2] != b"PK" else "the file is corrupt"
        raise SystemExit(f"Akeeba's download didn't match the published checksum (HTTP {r.status_code}, "
                         f"{len(data)} bytes): {hint}.")
    dest.write_bytes(data)
    dest.chmod(0o600)
    log(f"saved {dest} (SHA-512 verified)")
    return dest


def install_pro(remote: Remote, site: Site, apply: bool, log=print) -> None:
    st = status(remote)
    jv = st.get("joomla") or remote.joomla_version() or ""
    if st.get("installed") and st.get("pro"):
        log(f"Akeeba Backup Professional {st['version']} is already installed.")
        if not st.get("dlid_set") and apply:
            _set_dlid(remote, site, log)
        return
    rel = pro_release(jv)
    have = f"Core {st['version']}" if st.get("installed") else "not installed"
    tag = "APPLY " if apply else "DRYRUN"
    log(f"{tag} install Akeeba Backup Professional {rel['version']} for Joomla {jv} (now: {have}); "
        "the Core profiles, settings and backup records stay")
    log(f"{tag} store the Download ID in Akeeba's options so Joomla can update Pro")
    if not apply:
        return
    pkg = download_pro(site, rel, log)
    res = J.install_package(remote, pkg, log=log)
    after = status(remote)
    if not (after.get("pro") and after.get("s3_engine")):
        raise SystemExit(f"Joomla installed {res.get('name')} {res.get('version')}, but Akeeba still reports "
                         f"pro={after.get('pro')} s3_engine={after.get('s3_engine')}. Check Extensions → Manage.")
    log(f"Akeeba Backup Professional {after['version']} installed.")
    _set_dlid(remote, site, log)


def _set_dlid(remote: Remote, site: Site, log=print) -> None:
    res = J.run(remote, SET_DLID, {"dlid": S.secret(site, "JS3_AKEEBA_DLID", "Akeeba Download ID")})
    log(f"Download ID saved in Akeeba's options ({res['update_sites']} update site(s) updated)")
