"""Amazon S3 access from this machine (boto3), and the checks that keep the bill safe.

The buckets, IAM users and CloudFront are managed in their own repository; js3 only checks them and uploads
the site's existing media. The cost checks (`cost_checks`, enforced by `require_safe` before js3 configures
anything that makes files reachable) make sure nobody can run up a transfer bill:

* the bucket is private: anonymous requests straight to S3 get 403 (and S3 doesn't bill 403s from outside
  the account or organization)
* media is served only through CloudFront (Origin Access Control), never from an S3 URL, and objects carry no
  public ACL
* Akeeba archives can't be fetched through CloudFront, and backups and media live in separate folders
* the site's keys are not the account's root keys
Rate limiting itself belongs to CloudFront (a flat-rate plan or AWS WAF); see docs/s3.md.
"""
from __future__ import annotations

import time
from urllib.parse import quote, urlparse

import boto3
import requests
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from jmig.config import Site

from . import settings as S

UA = {"User-Agent": "js3/1.0"}


def client(site: Site, scope: str, service: str = "s3"):
    c = S.creds(site, scope)
    return boto3.client(service, aws_access_key_id=c.access_key, aws_secret_access_key=c.secret_key,
                        region_name=S.region(site, scope),
                        config=Config(retries={"max_attempts": 8, "mode": "adaptive"}, user_agent_extra="js3/1.0"))


def _code(e: Exception) -> str:
    return e.response.get("Error", {}).get("Code", "?") if isinstance(e, ClientError) else type(e).__name__


def media_acl(site: Site, s3=None) -> str:
    """'none' (default: CloudFront with Origin Access Control reads private objects) or 'public-read'."""
    return "public-read" if S.media(site)["acl"] == "public-read" else "none"


# ── pure helpers (unit-tested) ──────────────────────────────────────────────
def is_s3_host(host: str) -> bool:
    host = host.lower().split(":")[0]
    return host.endswith(".amazonaws.com") and (".s3." in f".{host}" or host.startswith("s3") or ".s3-" in host)


def cloudfront_root(media_url: str, media_dir: str, explicit: str = "") -> str:
    """The distribution's root URL: JS3_CLOUDFRONT_URL, or JS3_MEDIA_URL without its trailing media folder."""
    if explicit:
        return explicit.rstrip("/")
    url = media_url.rstrip("/")
    suffix = "/" + media_dir.strip("/")
    if media_dir and url.endswith(suffix):
        return url[: -len(suffix)]
    u = urlparse(url)
    return f"{u.scheme}://{u.netloc}" if not u.path.strip("/") else ""


def overlaps(a: str, b: str) -> bool:
    a, b = a.strip("/") + "/", b.strip("/") + "/"
    return a.startswith(b) or b.startswith(a)


def _s3_url(bucket: str, region: str, key: str = "") -> str:
    return f"https://{bucket}.s3.{region}.amazonaws.com/{quote(key)}"


def _anon(method: str, url: str, **kw) -> tuple[int, dict]:
    try:
        r = requests.request(method, url, timeout=20, allow_redirects=False, headers={**UA, **kw.pop("headers", {})},
                             stream=True, **kw)
        r.close()
        return r.status_code, {k.lower(): v for k, v in r.headers.items()}
    except requests.RequestException:
        return 0, {}


def _via_cloudfront(headers: dict) -> bool:
    return "x-amz-cf-id" in headers or "cloudfront" in headers.get("via", "").lower() \
        or "cloudfront" in headers.get("x-cache", "").lower()


def _first_key(s3, bucket: str, prefix: str) -> str | None:
    try:
        objs = s3.list_objects_v2(Bucket=bucket, Prefix=prefix.strip("/") + "/", MaxKeys=50).get("Contents", [])
    except ClientError:
        return None
    return next((o["Key"] for o in objs if not o["Key"].endswith("/") and o.get("Size", 0) > 0), None) \
        or next((o["Key"] for o in objs if not o["Key"].endswith("/")), None)


# ── basic bucket checks ─────────────────────────────────────────────────────
def check(site: Site, scope: str, prefix: str, write_test: bool = False) -> list[tuple[str, str]]:
    """Read-only checks of the bucket for `scope` (plus an optional write/delete of one tiny object)."""
    bucket = S.backup(site)["bucket"] if scope == "BACKUP" else S.media(site)["bucket"]
    want_region = S.region(site, scope)
    tag = scope.lower()
    out: list[tuple[str, str]] = []
    s3 = client(site, scope)
    try:
        s3.head_bucket(Bucket=bucket)
        out.append(("OK", f"{tag}: bucket {bucket} is reachable with these keys"))
    except (ClientError, BotoCoreError) as e:
        out.append(("BLOCKER", f"{tag}: bucket {bucket}: {_code(e)} (wrong name, keys or permissions)"))
        return out
    try:
        loc = s3.get_bucket_location(Bucket=bucket).get("LocationConstraint") or "us-east-1"
        out.append(("OK" if loc == want_region else "BLOCKER",
                    f"{tag}: bucket region {loc}" + ("" if loc == want_region else f", but the site file says {want_region}")))
    except ClientError as e:
        out.append(("INFO", f"{tag}: can't read the bucket region ({_code(e)}); using {want_region}"))
    try:
        r = s3.list_objects_v2(Bucket=bucket, Prefix=prefix.strip("/") + "/", MaxKeys=1000)
        out.append(("OK", f"{tag}: can list s3://{bucket}/{prefix.strip('/')}/ ({r.get('KeyCount', 0)} objects"
                          f"{'+' if r.get('IsTruncated') else ''})"))
    except ClientError as e:
        out.append(("BLOCKER", f"{tag}: can't list s3://{bucket}/{prefix.strip('/')}/: {_code(e)}"))
    if write_test:
        key = f"{prefix.strip('/')}/.js3-write-test-{int(time.time())}"
        try:
            s3.put_object(Bucket=bucket, Key=key, Body=b"js3")
        except ClientError as e:
            out.append(("BLOCKER", f"{tag}: can't write to s3://{bucket}/{prefix.strip('/')}/: {_code(e)}"))
            return out
        try:
            s3.delete_object(Bucket=bucket, Key=key)
            out.append(("OK", f"{tag}: can write and delete in s3://{bucket}/{prefix.strip('/')}/"))
        except ClientError as e:
            out.append(("WARN" if scope == "MEDIA" else "INFO",
                        f"{tag}: can write but not delete ({_code(e)}); the 3-byte test object {key} stays"
                        + (". Without s3:DeleteObject the Media Manager can't delete, rename or move files in S3."
                           if scope == "MEDIA" else ". Akeeba's remote quotas (deleting old backups) need s3:DeleteObject; "
                                                    "a lifecycle rule on the folder does the same job.")))
    return out


# ── cost safety ────────────────────────────────────────────────────────────
def cost_checks(site: Site, scopes: tuple[str, ...] = ("BACKUP", "MEDIA"), canary: bool = False) -> list[tuple[str, str]]:
    """Checks that a stranger can't make this site's S3 setup cost money. BLOCKERs stop js3 (require_safe)."""
    out: list[tuple[str, str]] = []
    use_b = "BACKUP" in scopes and bool(site.get("JS3_BACKUP_BUCKET"))
    use_m = "MEDIA" in scopes and bool(site.get("JS3_MEDIA_BUCKET"))
    b = S.backup(site) if use_b or site.get("JS3_BACKUP_BUCKET") else None
    m = S.media(site) if use_m or site.get("JS3_MEDIA_BUCKET") else None

    # keys: never the account's root keys (they can't be limited and can delete everything)
    for scope in ("BACKUP", "MEDIA"):
        if (scope == "BACKUP" and use_b) or (scope == "MEDIA" and use_m):
            try:
                arn = client(site, scope, "sts").get_caller_identity()["Arn"]
                if arn.endswith(":root"):
                    out.append(("BLOCKER", f"{scope.lower()}: these are the AWS account's root keys. Use the site's "
                                           "own IAM user, limited to its folder."))
                else:
                    out.append(("OK", f"{scope.lower()}: keys belong to {arn.split(':')[-1]}"))
            except (ClientError, BotoCoreError) as e:
                out.append(("WARN", f"{scope.lower()}: can't identify the keys ({_code(e)})"))

    # backups and media must not share a folder: CloudFront serves the media folder to the world
    if b and m and b["bucket"] == m["bucket"] and overlaps(b["directory"], m["directory"]):
        out.append(("BLOCKER", f"backups ({b['directory'].strip('/')}/) and media ({m['directory']}/) overlap in "
                               f"{b['bucket']}: CloudFront would serve the backup archives. Use separate folders."))

    if use_m:
        s3 = client(site, "MEDIA")
        if media_acl(site) == "public-read":
            out.append(("BLOCKER", "media: JS3_MEDIA_ACL=public-read makes every file downloadable straight from S3, "
                                   "around CloudFront and its limits. Use none (CloudFront reads private objects)."))
        url = m["url"]
        host = urlparse(url).netloc
        if not url:
            out.append(("BLOCKER", "media: JS3_MEDIA_URL not set (the CloudFront URL of the media folder)"))
        elif is_s3_host(host):
            out.append(("BLOCKER", f"media: JS3_MEDIA_URL points straight at S3 ({host}). Serve media through "
                                   "CloudFront: an S3 URL has no rate limit, no flat-rate plan and no WAF."))
        else:
            key = _first_key(s3, m["bucket"], m["directory"])
            rel = key[len(m["directory"]) + 1:] if key and m["directory"] else key
            own = {"Referer": site.url + "/"}  # the distribution serves files only to the site's own pages
            st, hd = _anon("HEAD", f"{url}/{quote(rel)}" if rel else f"{url}/", headers=own)
            if not _via_cloudfront(hd):
                out.append(("BLOCKER", f"media: {url} doesn't answer through CloudFront (HTTP {st}). JS3_MEDIA_URL must "
                                       "be the site's CloudFront distribution (or a domain on it)."))
            else:
                out.append(("OK", f"media: {host} is CloudFront" + (f" (HTTP {st} for {rel})" if rel else "")))
                if rel:
                    st2, _ = _anon("HEAD", f"{url}/{quote(rel)}", headers={"Referer": "https://hotlink.invalid/"})
                    out.append(("OK", "media: other sites can't embed the files (foreign Referer → "
                                      f"HTTP {st2})") if st2 in (403, 401) else
                               ("WARN", f"media: a foreign Referer still gets HTTP {st2}: anyone can embed the files. "
                                        "Add a Referer check on the distribution (CloudFront Function or WAF)."))
                    st3, _ = _anon("HEAD", f"{url}/{quote(rel)}")
                    out.append(("OK", f"media: requests without a Referer are refused (HTTP {st3})") if st3 in (403, 401)
                               else ("WARN", f"media: a request without a Referer gets HTTP {st3}: scripts and direct "
                                             "links can download the files"))
        out += _private_bucket(s3, m["bucket"], m["region"], m["directory"], "media")

    if use_b:
        s3b = client(site, "BACKUP")
        out += _private_bucket(s3b, b["bucket"], b["region"], b["directory"], "backup")
        root = cloudfront_root(m["url"], m["directory"], site.get("JS3_CLOUDFRONT_URL")) if m and m["url"] else \
            site.get("JS3_CLOUDFRONT_URL").rstrip("/")
        if not root:
            out.append(("WARN", "backup: can't tell the CloudFront URL, so js3 can't check that backups aren't served "
                                "through it. Set JS3_CLOUDFRONT_URL (the distribution's root URL)."))
        else:
            key = _first_key(s3b, b["bucket"], b["directory"])
            if key is None and canary:
                key = f"{b['directory'].strip('/')}/js3-canary.txt"
                try:
                    s3b.put_object(Bucket=b["bucket"], Key=key, Body=b"js3 canary: must not be reachable via CloudFront\n")
                except ClientError as e:
                    key = None
                    out.append(("WARN", f"backup: couldn't write the canary object ({_code(e)})"))
            if key is None:
                out.append(("INFO", "backup: nothing in the backup folder yet; `akeeba-verify` repeats the CloudFront "
                                    "check after the first backup (or run `check --write-test`)"))
            else:
                st, hd = _anon("HEAD", f"{root}/{quote(key)}")  # HEAD: nothing is downloaded
                if st == 200:
                    out.append(("BLOCKER", f"backup: {key} can be downloaded through CloudFront ({root}). Backup "
                                           "archives hold the whole site and database; anyone with a link costs you "
                                           "transfer. Limit the distribution's read grant to the media folder."))
                else:
                    out.append(("OK", f"backup: archives aren't served through CloudFront (HTTP {st} for {key})"))
    return out


def _private_bucket(s3, bucket: str, region: str, prefix: str, tag: str) -> list[tuple[str, str]]:
    out = []
    st, _ = _anon("GET", _s3_url(bucket, region) + "?list-type=2&max-keys=1")
    out.append(("OK", f"{tag}: anonymous listing of {bucket} is refused (HTTP {st})") if st in (403, 401) else
               ("BLOCKER", f"{tag}: anyone can list {bucket} (HTTP {st}). Turn on Block Public Access.") if st == 200 else
               ("WARN", f"{tag}: anonymous listing of {bucket} answered HTTP {st}"))
    key = _first_key(s3, bucket, prefix)
    if key:
        st, _ = _anon("HEAD", _s3_url(bucket, region, key))
        out.append(("OK", f"{tag}: objects can't be fetched straight from S3 (HTTP {st})") if st in (403, 401) else
                   ("BLOCKER", f"{tag}: {key} can be downloaded straight from S3 without keys (HTTP {st}). "
                               "Make the bucket private (Block Public Access, no public ACLs or policy).")
                   if st == 200 else ("WARN", f"{tag}: anonymous HEAD of {key} answered HTTP {st}"))
    return out


def require_safe(site: Site, scope: str, log=print) -> None:
    """Stop before js3 makes files reachable unless the cost checks for `scope` pass."""
    rows = cost_checks(site, (scope,))
    bad = [msg for level, msg in rows if level == "BLOCKER"]
    for level, msg in rows:
        if level in ("WARN", "BLOCKER"):
            log(f"{level:7} {msg}")
    if bad:
        raise SystemExit(f"Stopped: {len(bad)} cost-safety BLOCKER(s) above. Fix them in the S3/CloudFront setup "
                         f"and run `js3 {site.name} check` again.")
