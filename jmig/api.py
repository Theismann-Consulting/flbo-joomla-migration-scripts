"""Joomla 4+ Web Services API client (preferred over direct DB writes).

Create a token in the target site: Users → Manage → (your user) → Joomla API Token,
and make sure the 'API Authentication - Web Services Joomla Token' and the relevant
'Web Services - *' plugins are enabled. Put it in sites/<site>.env as JMIG_API_TOKEN, or leave it blank to be prompted.
J3 has no Web Services API.
"""
from __future__ import annotations

import getpass

import requests

from .config import Site


class JoomlaAPI:
    def __init__(self, site: Site, token: str | None = None):
        self.base = f"{site.url}/api/index.php/v1"
        token = token or site.get("JMIG_API_TOKEN") or getpass.getpass("Joomla API token (not stored): ")
        self.s = requests.Session()
        self.s.headers.update({"X-Joomla-Token": token, "Accept": "application/vnd.api+json",
                               "Content-Type": "application/json", "User-Agent": "jmig/1.0"})

    def _req(self, method: str, path: str, **kw) -> dict:
        r = self.s.request(method, f"{self.base}/{path.lstrip('/')}", timeout=60, **kw)
        if r.status_code >= 400:
            raise RuntimeError(f"{method} {path}: HTTP {r.status_code} {r.text[:300]}")
        return r.json() if r.content else {}

    def get_all(self, path: str, params: dict | None = None) -> list[dict]:
        out, params = [], dict(params or {}, **{"page[limit]": 100, "page[offset]": 0})
        while True:
            data = self._req("GET", path, params=params).get("data", [])
            out += data
            if len(data) < 100:
                return out
            params["page[offset]"] += 100

    def extensions(self) -> list[dict]:
        return self.get_all("extensions")

    def set_plugin_enabled(self, plugin_id: int, enabled: bool) -> dict:
        return self._req("PATCH", f"plugins/{plugin_id}", json={"enabled": 1 if enabled else 0})

    def ping(self) -> bool:
        try:
            self._req("GET", "extensions", params={"page[limit]": 1})
            return True
        except Exception:
            return False
