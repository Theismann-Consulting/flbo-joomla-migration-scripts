"""Offline tests for js3 (no server, no AWS).

    pipenv run pytest -q tests/test_js3.py
"""
from __future__ import annotations

import json
import re
import zipfile

import pytest

from js3 import akeeba as A
from js3 import media as M
from js3 import plugin as P

ROOT = "https://cdn.example.org/media/mysite-dev"
BASE = ROOT + "/images"  # where images/ lands
FILES = {"images/logo.png", "images/photos/boat 1.jpg", "images/photos/regatta.jpg", "images/docs/rules.pdf",
         "images/a&b.jpg", "files/newsletters/2026-spring.pdf", "video/race.mp4"}


def rw(base_path: str = "") -> M.Rewriter:
    return M.Rewriter(["images", "files", "video"], FILES, ROOT, ["mysite.org", "www.mysite.org"], "js3-s3",
                      base_path)


@pytest.mark.parametrize("text,expected", [
    ('<img src="images/logo.png">', f'<img src="{BASE}/logo.png">'),
    ('<img src="/images/logo.png" alt="x">', f'<img src="{BASE}/logo.png" alt="x">'),
    ('<img src="https://www.mysite.org/images/logo.png">', f'<img src="{BASE}/logo.png">'),
    ('<a href="http://mysite.org/images/docs/rules.pdf">', f'<a href="{BASE}/docs/rules.pdf">'),
    ("background:url(images/logo.png)", f"background:url({BASE}/logo.png)"),
    ('<img src="images/photos/boat 1.jpg">', f'<img src="{BASE}/photos/boat%201.jpg">'),
    ('<img src="images/photos/boat%201.jpg">', f'<img src="{BASE}/photos/boat%201.jpg">'),
    ('<img src="images/a&amp;b.jpg">', f'<img src="{BASE}/a&b.jpg">'),
])
def test_rewrite_html_forms(text, expected):
    assert rw().rewrite(text)[0] == expected


@pytest.mark.parametrize("text", [
    '<img src="templates/mytpl/images/logo.png">',     # a template's own images folder
    '<img src="https://other.org/images/logo.png">',   # another site
    '<img src="images/unknown.png">',                  # not synced
    '<img src="media/images/logo.png">',
    "myimages/logo.png",
])
def test_rewrite_leaves_other_references(text):
    new, hits = rw().rewrite(text)
    assert new == text and hits == []


def test_rewrite_json_escaped_and_media_field():
    # Joomla 4+ image fields: URL plus the Media Manager adapter fragment, JSON-escaped in #__content.images
    val = json.dumps({"image_intro": "images/photos/regatta.jpg#joomlaImage://local-images/photos/regatta.jpg"
                                     "?width=800&height=600", "float_intro": ""}).replace("/", "\\/")  # as PHP stores it
    new, hits = rw().rewrite(val)
    data = json.loads(new)
    assert data["image_intro"] == (f"{BASE}/photos/regatta.jpg#joomlaImage://js3-s3/images/photos/regatta.jpg"
                                   "?width=800&height=600")
    assert "\\/" in new  # escaping style kept
    assert hits == [("images/photos/regatta.jpg", f"{BASE}/photos/regatta.jpg")]


def test_rewrite_several_references_in_one_value():
    text = 'srcset="images/logo.png 1x, images/photos/regatta.jpg 2x" data-x="images/logo.png images/docs/rules.pdf"'
    new, hits = rw().rewrite(text)
    assert new == (f'srcset="{BASE}/logo.png 1x, {BASE}/photos/regatta.jpg 2x" '
                   f'data-x="{BASE}/logo.png {BASE}/docs/rules.pdf"')
    assert len(hits) == 4


def test_rewrite_is_idempotent():
    once, _ = rw().rewrite('<img src="images/logo.png"> <img src="/images/photos/regatta.jpg">')
    twice, hits = rw().rewrite(once)
    assert twice == once and hits == []


def test_rewrite_subfolder_site():
    r = rw("dev")
    assert r.rewrite('<img src="/dev/images/logo.png">')[0] == f'<img src="{BASE}/logo.png">'
    assert r.rewrite('<img src="https://mysite.org/dev/images/logo.png">')[0] == f'<img src="{BASE}/logo.png">'
    assert r.rewrite('<img src="images/logo.png">')[0] == f'<img src="{BASE}/logo.png">'
    # the domain root's images/ is a different folder on a subfolder site
    assert r.rewrite('<img src="https://mysite.org/images/logo.png">')[1] == []


def test_rewrite_other_upload_folders():
    text = ('<a href="files/newsletters/2026-spring.pdf">Spring</a>'
            '<video src="/video/race.mp4"></video><a href="files/other.pdf">x</a>')
    new, hits = rw().rewrite(text)
    assert new == (f'<a href="{ROOT}/files/newsletters/2026-spring.pdf">Spring</a>'
                   f'<video src="{ROOT}/video/race.mp4"></video><a href="files/other.pdf">x</a>')
    assert len(hits) == 2


def test_media_file_filter():
    assert M.media_file("rules.pdf") and M.media_file("race.MP4") and M.media_file("spring.docx")
    for name in ("index.html", ".htaccess", "shell.php", "x.PHTML", "run.sh", ".hidden.jpg"):
        assert not M.media_file(name), name


def test_s3_key_and_url():
    assert M.s3_key("media/mysite-dev", "images/photos/boat 1.jpg") == "media/mysite-dev/images/photos/boat 1.jpg"
    assert M.s3_key("", "images/logo.png") == "images/logo.png"
    assert M.public_url(ROOT, "images/photos/boat 1.jpg") == f"{BASE}/photos/boat%201.jpg"


@pytest.mark.parametrize("pattern,jv,ok", [
    (r"((4\.(4|5))|(5\.(0|1|2|3|4|5|6|7|8|9|10))|(6\.(0|1|2|3)))", "6.2.2", True),
    (r"((4\.(4|5))|(5\.(0|1|2|3|4|5|6|7|8|9|10))|(6\.(0|1|2|3)))", "5.4.11", True),
    (r"((4\.(3|4|5))|(5\.(0|1|2|3|4|5|6|7|8|9|10)))", "6.2.2", False),
])
def test_akeeba_platform_match(pattern, jv, ok):
    assert A._platform_ok(pattern, jv) is ok


def test_plugin_package(tmp_path, monkeypatch):
    monkeypatch.setattr(P, "REPORTS_DIR", tmp_path)
    z = P.build(log=lambda *_: None)
    names = set(zipfile.ZipFile(z).namelist())
    assert "js3.xml" in names and "services/provider.php" in names and "vendor/autoload.php" in names
    assert "vendor/js3/s3/src/Connector.php" in names
    xml = zipfile.ZipFile(z).read("js3.xml").decode()
    assert "<updateservers>" not in xml and 'plugin="js3"' in xml
    # no reference may remain to the original names (they would clash with Akeeba Backup's own S3 code)
    for n in names:
        if n.endswith(".php") or n.endswith(".xml"):
            src = zipfile.ZipFile(z).read(n).decode()
            assert "Akeeba\\Engine" not in src and "Akeeba\\Plugin" not in src and "AKEEBAENGINE" not in src, n
            assert not re.search(r"Joomla\\CMS\\Filesystem\\", src), n  # removed in Joomla 6


# ── cost safety helpers ─────────────────────────────────────────────────────────
from js3 import bucket as B  # noqa: E402


@pytest.mark.parametrize("host,s3", [
    ("mybucket.s3.us-east-2.amazonaws.com", True), ("s3.amazonaws.com", True),
    ("mybucket.s3-website-us-east-1.amazonaws.com", True), ("s3.us-east-2.amazonaws.com", True),
    ("d1234abcd.cloudfront.net", False), ("media.mysite.org", False), ("ec2-1-2-3-4.compute.amazonaws.com", False),
])
def test_is_s3_host(host, s3):
    assert B.is_s3_host(host) is s3


def test_cloudfront_root():
    assert B.cloudfront_root("https://d1.cloudfront.net/dev/media", "dev/media") == "https://d1.cloudfront.net"
    assert B.cloudfront_root("https://d1.cloudfront.net/dev/media/", "dev/media") == "https://d1.cloudfront.net"
    assert B.cloudfront_root("https://d1.cloudfront.net", "") == "https://d1.cloudfront.net"
    assert B.cloudfront_root("https://d1.cloudfront.net/x", "dev/media") == ""  # can't tell: ask for JS3_CLOUDFRONT_URL
    assert B.cloudfront_root("https://d1.cloudfront.net/x", "dev/media", "https://d1.cloudfront.net/") == \
        "https://d1.cloudfront.net"


@pytest.mark.parametrize("a,b,overlap", [
    ("/dev/backups", "dev/media", False), ("/dev", "dev/media", True), ("dev/media", "dev/media/x", True),
    ("dev/backups", "dev/backups-old", False), ("prod/backups", "dev/media", False),
])
def test_overlaps(a, b, overlap):
    assert B.overlaps(a, b) is overlap


def test_cdn_site_and_default_directory():
    from jmig.config import Site
    from js3 import settings as S
    assert S.cdn_site(Site("mysite-dev", {})) == "mysite"
    assert S.cdn_site(Site("my-club-prod", {})) == "myclub"
    assert S.cdn_site(Site("x-dev", {"JS3_CDN_SITE": "othersite"})) == "othersite"
    m = S.media(Site("mysite-dev", {"JS3_MEDIA_BUCKET": "b"}))
    assert m["directory"] == "dev/media/mysite"
    assert S.backup(Site("mysite-prod", {"JS3_BACKUP_BUCKET": "b"}))["directory"] == "/prod/backups"
