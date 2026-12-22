"""Locks the clips, covers and captions (AES-256-GCM) so the public repository only holds unreadable files.

The key is 32 random bytes in base64: %USERPROFILE%\\.secrets\\ton-clip-key.txt on the PC, the CLIP_KEY secret on GitHub.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os

from script_io import ScriptError

MAGIC = b"TON1"


def _key() -> bytes:
    raw = os.environ.get("CLIP_KEY", "").strip()
    key = base64.b64decode(raw) if raw else b""
    if len(key) != 32:
        raise ScriptError("CLIP_KEY is missing or not 32 bytes: run push.py --secrets on the PC")
    return key


def lock(data: bytes, name: str) -> bytes:
    """Same content + name -> same bytes, so push.py can tell what changed. The nonce depends on the content."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    key = _key()
    nonce = hmac.new(key, name.encode() + b"\0" + hashlib.sha256(data).digest(), hashlib.sha256).digest()[:12]
    return MAGIC + nonce + AESGCM(key).encrypt(nonce, data, name.encode())


def unlock(blob: bytes, name: str) -> bytes:
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    if blob[:4] != MAGIC:
        raise ScriptError(f"{name}: not a locked file")
    try:
        return AESGCM(_key()).decrypt(blob[4:16], blob[16:], name.encode())
    except InvalidTag:
        raise ScriptError(f"{name}: wrong CLIP_KEY or damaged file") from None


if __name__ == "__main__":   # python locker.py lock|unlock NAME  <in  >out   (used by push.py on the PC)
    import sys
    sys.stdout.buffer.write({"lock": lock, "unlock": unlock}[sys.argv[1]](sys.stdin.buffer.read(), sys.argv[2]))
