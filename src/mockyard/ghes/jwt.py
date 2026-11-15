"""App JWTs: decoding, claim checks and (strict mode) RS256 verification without dependencies.

RS256 is RSASSA-PKCS1-v1_5 with SHA-256 (RFC 7518 3.3, RFC 8017 8.2.2): ``s^e mod n`` must equal
``0x00 01 FF.. 00 || DigestInfo(SHA-256) || hash``. Public keys are read from PEM
(``BEGIN PUBLIC KEY``, SubjectPublicKeyInfo, or ``BEGIN RSA PUBLIC KEY``, PKCS#1) with a minimal
DER reader. Only verification is implemented: the emulator never signs.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
from dataclasses import dataclass
from typing import Any

SHA256_DIGEST_INFO = bytes.fromhex("3031300d060960864801650304020105000420")
RSA_OID = bytes.fromhex("2a864886f70d010101")
MAX_LIFETIME = 600
CLOCK_SKEW = 60


class JwtError(ValueError):
    """The token is malformed or its claims are unacceptable; ``str()`` is the API message."""


@dataclass(frozen=True)
class Jwt:
    header: dict[str, Any]
    claims: dict[str, Any]
    signing_input: bytes
    signature: bytes


def b64url_decode(part: str) -> bytes:
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


JWT_RE = re.compile(r"^[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*$")


def looks_like_jwt(token: str) -> bool:
    return bool(JWT_RE.match(token)) and token.startswith("eyJ")


def decode(token: str) -> Jwt:
    try:
        h, c, s = token.split(".")
        header = json.loads(b64url_decode(h))
        claims = json.loads(b64url_decode(c))
        sig = b64url_decode(s)
    except (ValueError, json.JSONDecodeError) as exc:
        raise JwtError("A JSON web token could not be decoded") from exc
    if not isinstance(header, dict) or not isinstance(claims, dict):
        raise JwtError("A JSON web token could not be decoded")
    return Jwt(header, claims, f"{h}.{c}".encode(), sig)


def check_times(claims: dict[str, Any], now: float) -> None:
    """GitHub's documented rules: ``iat`` not in the future (60 s skew allowed), ``exp`` in the
    future and at most 10 minutes after ``iat``."""
    iat, exp = claims.get("iat"), claims.get("exp")
    if not isinstance(iat, int | float) or isinstance(iat, bool):
        raise JwtError("'Issued at' claim ('iat') must be an Integer representing the time "
                       "that the assertion was issued.")
    if not isinstance(exp, int | float) or isinstance(exp, bool):
        raise JwtError("'Expiration time' claim ('exp') must be a numeric value representing "
                       "the future time at which the assertion expires.")
    if iat > now + CLOCK_SKEW:
        raise JwtError("'Issued at' claim ('iat') must be an Integer representing the time "
                       "that the assertion was issued.")
    if exp <= now:
        raise JwtError("'Expiration time' claim ('exp') must be a numeric value representing "
                       "the future time at which the assertion expires.")
    if exp - iat > MAX_LIFETIME + CLOCK_SKEW:
        raise JwtError("'Expiration time' claim ('exp') is too far in the future")


# ---------------------------------------------------------------------------- RS256


def _der(data: bytes, pos: int) -> tuple[int, bytes, int]:
    """One DER TLV at ``pos``: (tag, value, next position)."""
    tag = data[pos]
    length = data[pos + 1]
    pos += 2
    if length & 0x80:
        n = length & 0x7F
        length = int.from_bytes(data[pos : pos + n], "big")
        pos += n
    return tag, data[pos : pos + length], pos + length


def _rsa_numbers(pkcs1: bytes) -> tuple[int, int]:
    tag, seq, _ = _der(pkcs1, 0)
    if tag != 0x30:
        raise ValueError("RSAPublicKey is not a SEQUENCE")
    t1, n, p = _der(seq, 0)
    t2, e, _ = _der(seq, p)
    if t1 != 0x02 or t2 != 0x02:
        raise ValueError("RSAPublicKey: expected two INTEGERs")
    return int.from_bytes(n, "big"), int.from_bytes(e, "big")


def load_public_key(pem: str) -> tuple[int, int]:
    """``(n, e)`` from a PEM RSA public key."""
    m = re.search(r"-----BEGIN (RSA )?PUBLIC KEY-----(.+?)-----END (RSA )?PUBLIC KEY-----",
                  pem, re.S)
    if not m:
        raise ValueError("not a PEM public key (BEGIN PUBLIC KEY / BEGIN RSA PUBLIC KEY)")
    der = base64.b64decode("".join(m.group(2).split()))
    if m.group(1):
        return _rsa_numbers(der)
    tag, spki, _ = _der(der, 0)
    if tag != 0x30:
        raise ValueError("SubjectPublicKeyInfo is not a SEQUENCE")
    t_alg, alg, p = _der(spki, 0)
    t_bits, bits, _ = _der(spki, p)
    _, oid, _ = _der(alg, 0)
    if t_alg != 0x30 or oid != RSA_OID or t_bits != 0x03:
        raise ValueError("not an RSA public key")
    return _rsa_numbers(bits[1:])  # skip the unused-bits byte


def verify_rs256(public_key: tuple[int, int], signing_input: bytes, signature: bytes) -> bool:
    n, e = public_key
    k = (n.bit_length() + 7) // 8
    if len(signature) != k:
        return False
    em = pow(int.from_bytes(signature, "big"), e, n).to_bytes(k, "big")
    t = SHA256_DIGEST_INFO + hashlib.sha256(signing_input).digest()
    if k < len(t) + 11:
        return False
    expected = b"\x00\x01" + b"\xff" * (k - len(t) - 3) + b"\x00" + t
    return hmac.compare_digest(em, expected)
