"""Random temporary links for Instagram to fetch a clip from: a preview channel of the Firebase Hosting site, deleted
right after use (and expiring by itself in an hour if the run dies). Uses the FIREBASE_CREDENTIALS service account.
The links are never printed: this repository's logs are public.
"""
from __future__ import annotations

import gzip
import hashlib
import os
import secrets
from contextlib import contextmanager
from pathlib import Path

from script_io import ScriptError

SITE = "chiwitton"
API = "https://firebasehosting.googleapis.com/v1beta1"


def _ok(r, what: str) -> dict:
    if r.status_code >= 400:
        raise ScriptError(f"temporary link, {what}: HTTP {r.status_code}")
    return r.json() if r.content else {}


@contextmanager
def links(files: list[Path]):
    from google.auth.transport.requests import AuthorizedSession
    from google.oauth2 import service_account

    s = AuthorizedSession(service_account.Credentials.from_service_account_file(
        os.environ["FIREBASE_CREDENTIALS"], scopes=["https://www.googleapis.com/auth/firebase.hosting"]))
    site, channel, version = f"{API}/sites/{SITE}", f"ig-{secrets.token_hex(6)}", None
    try:
        base = _ok(s.post(f"{site}/channels", params={"channelId": channel}, json={"ttl": "3600s"}, timeout=60),
                   "channel")["url"]
        version = _ok(s.post(f"{site}/versions", json={}, timeout=60), "version")["name"]
        paths, blobs = {}, {}
        for f in files:
            blob = gzip.compress(f.read_bytes(), 1, mtime=0)
            digest = hashlib.sha256(blob).hexdigest()
            blobs[digest] = blob
            paths[f"/{secrets.token_hex(16)}{f.suffix}"] = digest
        need = _ok(s.post(f"{API}/{version}:populateFiles", json={"files": paths}, timeout=60), "file list")
        for digest in need.get("uploadRequiredHashes") or []:
            _ok_upload(s.post(f"{need['uploadUrl']}/{digest}", data=blobs[digest], timeout=300,
                              headers={"Content-Type": "application/octet-stream"}))
        _ok(s.patch(f"{API}/{version}", params={"updateMask": "status"}, json={"status": "FINALIZED"}, timeout=60),
            "finish")
        _ok(s.post(f"{site}/channels/{channel}/releases", params={"versionName": version}, json={}, timeout=60),
            "release")
        yield [base + p for p in paths]
    finally:
        for url in (f"{site}/channels/{channel}", f"{API}/{version}" if version else None):
            if url and (r := s.delete(url, timeout=60)).status_code >= 400:
                print(f"  warning: temporary link clean-up: HTTP {r.status_code} (it expires within an hour)")


def _ok_upload(r) -> None:
    if r.status_code >= 400:
        raise ScriptError(f"temporary link, upload: HTTP {r.status_code}")
