"""Find where a broken page fails: temporarily enable Joomla debug, fetch, read the stack trace.

configuration.php is backed up locally, switched to debug mode (PHP notices off) for the
few seconds the fetch takes, and then restored, even if something fails. Because the debug
output is briefly public, this is meant for dev sites (the CLI asks for --allow-prod otherwise).
"""
from __future__ import annotations

import html
import re

import requests

from .config import Site, timestamp
from .remote import Remote

FRAME_RE = re.compile(r"((?:JROOT|/)[^\s<>\"']*?\.php)(?:</[^>]+>)?\s*(?::|\bline\s*|\()\s*(\d+)")


def _set(raw: str, key: str, value_quoted: str, value_bool: str) -> str:
    m = re.search(rf"(public\s+\${key}\s*=\s*)([^;]+);", raw)
    if not m:
        return raw
    cur = m.group(2).strip()
    val = value_quoted if cur.startswith("'") else value_bool
    return raw[:m.start(2)] + val + raw[m.end(2):]


def diagnose(remote: Remote, site: Site, urls: list[str], log=print) -> list[dict]:
    from .fixes import Fixer
    raw = remote.read_text("configuration.php")
    bak = site.subdir("backups") / f"configuration-{timestamp()}-diagnose.php"
    bak.write_text(raw)
    bak.chmod(0o600)
    # debug on → Joomla's error page includes the call stack; PHP notices stay off, because on newer
    # PHP versions deprecation output floods the page and hides the real error
    dbg = _set(_set(raw, "debug", "'1'", "true"), "error_reporting", "'none'", "'none'")
    fx = Fixer(remote, site, apply=True, log=lambda m: None)
    results = []
    try:
        fx._write_protected("configuration.php", dbg.encode())
        for url in urls:
            try:
                r = requests.get(url, timeout=60)
            except requests.RequestException as exc:
                results.append({"url": url, "status": 0, "message": str(exc), "frames": []})
                continue
            body = r.text
            title = re.search(r"<title>(.*?)</title>", body, re.S)
            msg = html.unescape(re.sub(r"\s+", " ", title.group(1))).strip() if title else ""
            php_err = re.search(r"<b>(Fatal error|Warning|Notice|Deprecated)</b>:\s*(.*?)<br", body, re.S)
            if php_err:
                msg = f"{php_err.group(1)}: {html.unescape(re.sub('<[^>]+>', '', php_err.group(2)))}"
            frames, seen = [], set()
            for m in FRAME_RE.finditer(re.sub(r"<(?!/?b>)[^>]+>", " ", body)):
                f = (m.group(1).replace("JROOT", ""), int(m.group(2)))
                if f not in seen:
                    seen.add(f)
                    frames.append(f"{f[0]}:{f[1]}")
            ours = [f for f in frames if "/templates/" in f or "/modules/" in f or "/plugins/" in f
                    or "/components/" in f and "/libraries/" not in f]
            results.append({"url": url, "status": r.status_code, "message": msg[:300],
                            "frames": frames[:15], "suspects": ours[:5]})
    finally:
        fx._write_protected("configuration.php", raw.encode())
        restored = remote.read_text("configuration.php") == raw
        log(f"configuration.php restored{'' if restored else ' — MISMATCH, check ' + str(bak)}")
    return results
