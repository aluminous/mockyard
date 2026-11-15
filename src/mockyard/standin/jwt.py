"""GitHub App JWTs (RFC 7519) with optional RS256 signing in pure Python.

GitHub requires ``alg: RS256`` with claims ``iat`` (a little in the past, for clock drift),
``exp`` (at most 10 minutes after ``iat``) and ``iss`` (the App id). With a private key the
signature is RSASSA-PKCS1-v1_5 over SHA-256 (RFC 8017 8.2.1), computed with a minimal DER
reader for ``BEGIN RSA PRIVATE KEY`` (PKCS#1) and ``BEGIN PRIVATE KEY`` (PKCS#8). Without a
key the token keeps the same structure and carries a placeholder signature, which the GHES
emulator accepts unless ``auth.strict`` is on.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path

SHA256_DIGEST_INFO = bytes.fromhex("3031300d060960864801650304020105000420")
RSA_OID = bytes.fromhex("2a864886f70d010101")
UNSIGNED = b"unsigned"


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _der(data: bytes, pos: int) -> tuple[int, bytes, int]:
    tag = data[pos]
    length = data[pos + 1]
    pos += 2
    if length & 0x80:
        n = length & 0x7F
        length = int.from_bytes(data[pos : pos + n], "big")
        pos += n
    return tag, data[pos : pos + length], pos + length


@dataclass(frozen=True)
class RsaPrivateKey:
    n: int
    d: int

    @property
    def size(self) -> int:
        return (self.n.bit_length() + 7) // 8


def _pkcs1(der: bytes) -> RsaPrivateKey:
    tag, seq, _ = _der(der, 0)
    if tag != 0x30:
        raise ValueError("RSAPrivateKey is not a SEQUENCE")
    values: list[int] = []
    pos = 0
    while pos < len(seq) and len(values) < 4:
        t, v, pos = _der(seq, pos)
        if t != 0x02:
            raise ValueError("RSAPrivateKey: expected INTEGER")
        values.append(int.from_bytes(v, "big"))
    if len(values) < 4:
        raise ValueError("RSAPrivateKey: too short")
    _version, n, _e, d = values
    return RsaPrivateKey(n=n, d=d)


def load_private_key(pem: str) -> RsaPrivateKey:
    m = re.search(r"-----BEGIN (RSA )?PRIVATE KEY-----(.+?)-----END (RSA )?PRIVATE KEY-----",
                  pem, re.S)
    if not m:
        raise ValueError("not a PEM RSA private key (BEGIN RSA PRIVATE KEY / BEGIN PRIVATE KEY)")
    der = base64.b64decode("".join(m.group(2).split()))
    if m.group(1):
        return _pkcs1(der)
    tag, info, _ = _der(der, 0)
    if tag != 0x30:
        raise ValueError("PrivateKeyInfo is not a SEQUENCE")
    _, _version, p = _der(info, 0)
    t_alg, alg, p = _der(info, p)
    t_key, key, _ = _der(info, p)
    _, oid, _ = _der(alg, 0)
    if t_alg != 0x30 or oid != RSA_OID or t_key != 0x04:
        raise ValueError("not an RSA private key")
    return _pkcs1(key)


def sign_rs256(key: RsaPrivateKey, message: bytes) -> bytes:
    k = key.size
    t = SHA256_DIGEST_INFO + hashlib.sha256(message).digest()
    if k < len(t) + 11:
        raise ValueError("RSA key too short for SHA-256")
    em = b"\x00\x01" + b"\xff" * (k - len(t) - 3) + b"\x00" + t
    return pow(int.from_bytes(em, "big"), key.d, key.n).to_bytes(k, "big")


class AppJwt:
    """Builds App JWTs; ``key_path`` None means unsigned."""

    def __init__(self, app_id: int | str, key_path: str | Path | None = None,
                 lifetime: int = 540) -> None:
        self.app_id = str(app_id)
        self.lifetime = lifetime
        self.key = load_private_key(Path(key_path).read_text()) if key_path else None

    @property
    def signed(self) -> bool:
        return self.key is not None

    def token(self, now: float) -> str:
        header = {"alg": "RS256", "typ": "JWT"}
        claims = {"iat": int(now) - 60, "exp": int(now) + self.lifetime, "iss": self.app_id}
        signing_input = (
            b64url(json.dumps(header, separators=(",", ":")).encode())
            + "."
            + b64url(json.dumps(claims, separators=(",", ":")).encode())
        )
        sig = sign_rs256(self.key, signing_input.encode()) if self.key else UNSIGNED
        return f"{signing_input}.{b64url(sig)}"
