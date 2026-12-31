"""
Zero-dependency NIST P-256 (`ES256` / `secp256r1` + `SHA-256`) cryptographic bundle
signing and verification for `revit-wire` and `RevitPythonServer`.

Interoperates directly with `.NET` `System.Security.Cryptography.ECDsa` (`nistP256`,
IEEE P1363 64-byte `r || s` signatures and 65-byte uncompressed SEC1 `0x04 || X || Y`
or standard SubjectPublicKeyInfo PEM public keys) and OpenSSL PKCS#8 / SEC1 PEM keys
using pure Python standard library primitives (`hashlib`, `hmac`, `secrets`, `base64`).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets

SIGNATURE_FILENAME = ".revit-rpc.sig"

# NIST P-256 (secp256r1) curve parameters (FIPS 186-4)
_P = 0xFFFFFFFF00000001000000000000000000000000FFFFFFFFFFFFFFFFFFFFFFFF
_A = _P - 3
_B = 0x5AC635D8AA3A93E7B3EBBD55769886BC651D06B0CC53B0F63BCE3C3E27D2604B
_N = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
_GX = 0x6B17D1F2E12C4247F8BCE6E563A440F277037D812DEB33A0F4A13945D898C296
_GY = 0x4FE342E2FE1A7F9B8EE7EB4A7C0F9E162BCE33576B315ECECBB6406837BF51F5
_G = (_GX, _GY)

# Fixed ASN.1 DER prefixes for NIST P-256 SPKI public keys and PKCS#8 v1 private keys
_SPKI_P256_PREFIX = bytes.fromhex("3059301306072a8648ce3d020106082a8648ce3d030107034200")
_PKCS8_P256_PREFIX = bytes.fromhex(
    "308187020100301306072a8648ce3d020106082a8648ce3d030107046d306b0201010420"
)
_PKCS8_P256_PUB_MID = bytes.fromhex("a144034200")
_SEC1_P256_PRIV_PREFIX = bytes.fromhex("30770201010420")
_SEC1_P256_OID_MID = bytes.fromhex("a00a06082a8648ce3d030107a144034200")


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64_decode_any(text: str) -> bytes:
    cleaned = "".join(text.strip().split())
    pad = (-len(cleaned)) % 4
    if pad:
        cleaned += "=" * pad
    if "-" in cleaned or "_" in cleaned:
        return base64.urlsafe_b64decode(cleaned)
    return base64.b64decode(cleaned)


def _is_on_curve(pt) -> bool:
    if pt is None:
        return False
    x, y = pt
    if not (0 <= x < _P and 0 <= y < _P):
        return False
    return (y * y - (x * x * x + _A * x + _B)) % _P == 0


def _jacobian_double(X1: int, Y1: int, Z1: int):
    if Y1 == 0 or Z1 == 0:
        return (0, 1, 0)
    Y1_sq = (Y1 * Y1) % _P
    S = (4 * X1 * Y1_sq) % _P
    Z1_sq = (Z1 * Z1) % _P
    # Since A = -3 mod P, 3*X1^2 + A*Z1^4 = 3*(X1 - Z1^2)*(X1 + Z1^2)
    M = (3 * (X1 - Z1_sq) * (X1 + Z1_sq)) % _P
    X3 = (M * M - 2 * S) % _P
    Y1_4 = (Y1_sq * Y1_sq) % _P
    Y3 = (M * (S - X3) - 8 * Y1_4) % _P
    Z3 = (2 * Y1 * Z1) % _P
    return (X3, Y3, Z3)


def _jacobian_add(P1, P2):
    X1, Y1, Z1 = P1
    X2, Y2, Z2 = P2
    if Z1 == 0:
        return P2
    if Z2 == 0:
        return P1
    Z1_sq = (Z1 * Z1) % _P
    Z2_sq = (Z2 * Z2) % _P
    U1 = (X1 * Z2_sq) % _P
    U2 = (X2 * Z1_sq) % _P
    S1 = (Y1 * Z2 * Z2_sq) % _P
    S2 = (Y2 * Z1 * Z1_sq) % _P
    if U1 == U2:
        if S1 != S2:
            return (0, 1, 0)
        return _jacobian_double(X1, Y1, Z1)
    H = (U2 - U1) % _P
    R = (S2 - S1) % _P
    H_sq = (H * H) % _P
    H_cu = (H * H_sq) % _P
    U1_H_sq = (U1 * H_sq) % _P
    X3 = (R * R - H_cu - 2 * U1_H_sq) % _P
    Y3 = (R * (U1_H_sq - X3) - S1 * H_cu) % _P
    Z3 = (H * Z1 * Z2) % _P
    return (X3, Y3, Z3)


def _from_jacobian(J):
    X, Y, Z = J
    if Z == 0:
        return None
    Z_inv = pow(Z, -1, _P)
    Z_inv_sq = (Z_inv * Z_inv) % _P
    x = (X * Z_inv_sq) % _P
    y = (Y * Z_inv_sq * Z_inv) % _P
    return (x, y)


def _point_add(P1, P2):
    if P1 is None:
        return P2
    if P2 is None:
        return P1
    return _from_jacobian(_jacobian_add((P1[0], P1[1], 1), (P2[0], P2[1], 1)))


def _scalar_mul(k: int, pt):
    if k % _N == 0 or pt is None:
        return None
    result = (0, 1, 0)
    addend = (pt[0], pt[1], 1)
    scalar = k % _N
    while scalar > 0:
        if scalar & 1:
            result = _jacobian_add(result, addend)
        addend = _jacobian_double(*addend)
        scalar >>= 1
    return _from_jacobian(result)


def _encode_sec1_uncompressed(pt) -> bytes:
    x, y = pt
    return b"\x04" + x.to_bytes(32, "big") + y.to_bytes(32, "big")


def _rfc6979_generate_k(priv_scalar: int, msg_digest: bytes) -> int:
    """Deterministic ECDSA nonce generation per RFC 6979 (HMAC-SHA256 over P-256)."""
    x_bytes = priv_scalar.to_bytes(32, "big")
    h1_int = int.from_bytes(msg_digest, "big") % _N
    h1 = h1_int.to_bytes(32, "big")
    v = b"\x01" * 32
    k = b"\x00" * 32
    k = hmac.new(k, v + b"\x00" + x_bytes + h1, hashlib.sha256).digest()
    v = hmac.new(k, v, hashlib.sha256).digest()
    k = hmac.new(k, v + b"\x01" + x_bytes + h1, hashlib.sha256).digest()
    v = hmac.new(k, v, hashlib.sha256).digest()
    while True:
        v = hmac.new(k, v, hashlib.sha256).digest()
        cand = int.from_bytes(v, "big")
        if 1 <= cand < _N:
            return cand
        k = hmac.new(k, v + b"\x00", hashlib.sha256).digest()
        v = hmac.new(k, v, hashlib.sha256).digest()


def _strip_pem_armor(text: str) -> bytes:
    lines = [
        line.strip()
        for line in text.strip().splitlines()
        if line.strip() and not line.strip().startswith("-----")
    ]
    return _b64_decode_any("".join(lines))


def parse_public_key_bytes(public_key_str: str) -> bytes:
    """
    Parse a P-256 public key from:
      - 65-byte uncompressed SEC1 (`0x04 || X || Y`) encoded as base64url or standard base64
      - 91-byte ASN.1 DER SubjectPublicKeyInfo (base64 or `-----BEGIN PUBLIC KEY-----` PEM)
    Returns the validated 65-byte uncompressed SEC1 representation (`0x04 || X || Y`).
    """
    if not public_key_str or not isinstance(public_key_str, str):
        raise ValueError("Public key must be a non-empty string.")
    s = public_key_str.strip()
    raw = _strip_pem_armor(s) if "-----BEGIN" in s else _b64_decode_any(s)

    if len(raw) == len(_SPKI_P256_PREFIX) + 65 and raw.startswith(_SPKI_P256_PREFIX):
        sec1 = raw[len(_SPKI_P256_PREFIX) :]
    elif len(raw) == 65 and raw[0] == 0x04:
        sec1 = raw
    else:
        raise ValueError("Invalid NIST P-256 public key format or length.")

    x = int.from_bytes(sec1[1:33], "big")
    y = int.from_bytes(sec1[33:65], "big")
    if not _is_on_curve((x, y)):
        raise ValueError("Invalid NIST P-256 public key: point is not on curve.")
    return sec1


def parse_private_key_scalar(private_key_str: str) -> int:
    """
    Parse a P-256 private scalar `d` from PKCS#8 PEM (`-----BEGIN PRIVATE KEY-----`),
    SEC1 PEM (`-----BEGIN EC PRIVATE KEY-----`), 64-char hex, or 32-byte base64/base64url.
    """
    if not private_key_str or not isinstance(private_key_str, str):
        raise ValueError("Private key must be a non-empty string.")
    s = private_key_str.strip()
    if "-----BEGIN" in s:
        der = _strip_pem_armor(s)
        if der.startswith(_PKCS8_P256_PREFIX) and len(der) >= len(_PKCS8_P256_PREFIX) + 32:
            offset = len(_PKCS8_P256_PREFIX)
            d_bytes = der[offset : offset + 32]
        elif der.startswith(_SEC1_P256_PRIV_PREFIX) and len(der) >= len(_SEC1_P256_PRIV_PREFIX) + 32:
            offset = len(_SEC1_P256_PRIV_PREFIX)
            d_bytes = der[offset : offset + 32]
        else:
            # Generic ASN.1 OCTET STRING `04 20 <32-byte scalar>` lookup for OpenSSL PKCS#8/SEC1 variants
            marker = b"\x02\x01\x01\x04\x20"
            idx = der.find(marker)
            if idx == -1 or idx + len(marker) + 32 > len(der):
                raise ValueError("Unsupported EC private key PEM structure (expected NIST P-256).")
            d_bytes = der[idx + len(marker) : idx + len(marker) + 32]
    elif len(s) == 64 and all(c in "0123456789abcdefABCDEF" for c in s):
        d_bytes = bytes.fromhex(s)
    else:
        d_bytes = _b64_decode_any(s)
        if len(d_bytes) != 32:
            raise ValueError("Expected a 32-byte NIST P-256 private scalar.")

    d = int.from_bytes(d_bytes, "big")
    if not (1 <= d < _N):
        raise ValueError("NIST P-256 private scalar is out of valid range [1, N-1].")
    return d


def format_public_key_pem(public_key_b64url: str) -> str:
    """Format a 65-byte SEC1 public key string into a standard `-----BEGIN PUBLIC KEY-----` SPKI PEM."""
    sec1 = parse_public_key_bytes(public_key_b64url)
    spki_der = _SPKI_P256_PREFIX + sec1
    b64 = base64.b64encode(spki_der).decode("ascii")
    wrapped = "\n".join(b64[i : i + 64] for i in range(0, len(b64), 64))
    return f"-----BEGIN PUBLIC KEY-----\n{wrapped}\n-----END PUBLIC KEY-----\n"


def generate_signing_keypair() -> tuple[str, str]:
    """
    Generate a fresh NIST P-256 (`ES256`) keypair.
    Returns `(private_key_pkcs8_pem, public_key_b64url_sec1_65bytes)`.
    """
    d = secrets.randbelow(_N - 1) + 1
    pub_pt = _scalar_mul(d, _G)
    sec1_pub = _encode_sec1_uncompressed(pub_pt)

    pkcs8_der = _PKCS8_P256_PREFIX + d.to_bytes(32, "big") + _PKCS8_P256_PUB_MID + sec1_pub
    b64_priv = base64.b64encode(pkcs8_der).decode("ascii")
    wrapped_priv = "\n".join(b64_priv[i : i + 64] for i in range(0, len(b64_priv), 64))
    priv_pem = f"-----BEGIN PRIVATE KEY-----\n{wrapped_priv}\n-----END PRIVATE KEY-----\n"

    return priv_pem, _b64url_encode(sec1_pub)


def derive_public_key(private_key_str: str) -> str:
    """Derive the base64url 65-byte uncompressed SEC1 public key corresponding to `private_key_str`."""
    d = parse_private_key_scalar(private_key_str)
    pub_pt = _scalar_mul(d, _G)
    return _b64url_encode(_encode_sec1_uncompressed(pub_pt))


def sign_bytes_es256(message_bytes: bytes, private_key_str: str) -> str:
    """
    Sign `message_bytes` using deterministic ECDSA P-256 + SHA-256 (RFC 6979, low-S normalized).
    Returns base64url-encoded 64-byte IEEE P1363 `r || s` signature.
    """
    d = parse_private_key_scalar(private_key_str)
    digest = hashlib.sha256(message_bytes).digest()
    z = int.from_bytes(digest, "big") % _N

    k = _rfc6979_generate_k(d, digest)
    while True:
        R = _scalar_mul(k, _G)
        r = R[0] % _N if R is not None else 0
        if r != 0:
            s = (pow(k, -1, _N) * (z + r * d)) % _N
            if s != 0:
                if s > _N // 2:
                    s = _N - s
                sig64 = r.to_bytes(32, "big") + s.to_bytes(32, "big")
                return _b64url_encode(sig64)
        k = (k + 1) % (_N - 1) + 1


def verify_bytes_es256(message_bytes: bytes, signature_b64url: str, trusted_public_keys) -> bool:
    """
    Verify an IEEE P1363 64-byte `r || s` `ES256` signature against one or more `trusted_public_keys`.
    Returns `True` if valid under any trusted key, `False` otherwise.
    """
    if not signature_b64url or not isinstance(signature_b64url, str) or not trusted_public_keys:
        return False
    if isinstance(trusted_public_keys, str):
        trusted_public_keys = [trusted_public_keys]

    try:
        sig_raw = _b64_decode_any(signature_b64url)
    except Exception:
        return False
    if len(sig_raw) != 64:
        return False

    r = int.from_bytes(sig_raw[:32], "big")
    s = int.from_bytes(sig_raw[32:], "big")
    if not (1 <= r < _N and 1 <= s < _N):
        return False

    z = int.from_bytes(hashlib.sha256(message_bytes).digest(), "big") % _N
    w = pow(s, -1, _N)
    u1 = (z * w) % _N
    u2 = (r * w) % _N

    for key_str in trusted_public_keys:
        if not key_str:
            continue
        try:
            sec1 = parse_public_key_bytes(key_str)
        except ValueError:
            continue
        qx = int.from_bytes(sec1[1:33], "big")
        qy = int.from_bytes(sec1[33:65], "big")
        pt = _point_add(_scalar_mul(u1, _G), _scalar_mul(u2, (qx, qy)))
        if pt is not None and (pt[0] % _N) == r:
            return True
    return False


def canonicalize_bundle_manifest(manifest: dict, deps_zip_sha256: str | None = None) -> bytes:
    """
    Build the deterministic UTF-8 JSON message signed for a staged `revit-rpc` project bundle.
    Covers every relative file path + SHA-256 in `manifest` and optional `deps_zip_sha256`.
    """
    norm_manifest = {
        str(k).replace("\\", "/").lstrip("/"): str(v).lower()
        for k, v in sorted((manifest or {}).items())
    }
    norm_deps = str(deps_zip_sha256).lower() if deps_zip_sha256 else None
    payload = {
        "deps_zip_sha256": norm_deps,
        "manifest": norm_manifest,
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


def sign_bundle_manifest(
    manifest: dict,
    private_key_str: str,
    deps_zip_sha256: str | None = None,
) -> str:
    """Sign a `{rel_path: sha256}` project manifest (and optional `deps_zip_sha256`) with `ES256`."""
    canonical = canonicalize_bundle_manifest(manifest, deps_zip_sha256=deps_zip_sha256)
    return sign_bytes_es256(canonical, private_key_str)


def verify_bundle_manifest(
    manifest: dict,
    signature_b64url: str,
    trusted_public_keys,
    deps_zip_sha256: str | None = None,
) -> bool:
    """Verify a bundle signature over `manifest` and `deps_zip_sha256` against `trusted_public_keys`."""
    canonical = canonicalize_bundle_manifest(manifest, deps_zip_sha256=deps_zip_sha256)
    return verify_bytes_es256(canonical, signature_b64url, trusted_public_keys)


def write_project_signature_file(
    project_root: str,
    signature: str,
    manifest_hash: str,
    deps_zip_sha256: str | None = None,
    public_key: str | None = None,
) -> str:
    """Write `<project_root>/.revit-rpc.sig` containing the detached bundle signature metadata."""
    sig_path = os.path.join(os.path.abspath(project_root), SIGNATURE_FILENAME)
    data = {
        "algorithm": "ES256",
        "manifest_hash": manifest_hash,
        "deps_zip_sha256": deps_zip_sha256 or None,
        "signature": signature,
    }
    if public_key:
        data["public_key"] = public_key
    with open(sig_path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
        fh.write("\n")
    return sig_path


def read_project_signature_file(project_root: str) -> dict | None:
    """Load `<project_root>/.revit-rpc.sig` if present and valid JSON, else return `None`."""
    if not project_root:
        return None
    sig_path = os.path.join(os.path.abspath(project_root), SIGNATURE_FILENAME)
    if not os.path.isfile(sig_path):
        return None
    try:
        with open(sig_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None
