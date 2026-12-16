"""Intune content encryption (profile "ProfileVersion1").

Encrypted file layout:  HMAC-SHA256 (32 bytes) | IV (16 bytes) | AES-256-CBC ciphertext (PKCS7)
The HMAC is computed over IV + ciphertext with a separate random key. Intune
receives the keys, the HMAC and a SHA-256 digest of the plaintext on commit.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

CHUNK = 1024 * 1024


def _b64(b: bytes) -> str:
    return base64.b64encode(b).decode()


@dataclass
class EncryptionResult:
    encrypted_path: Path
    size: int
    size_encrypted: int
    file_encryption_info: dict


def encrypt_file(src: Path, dst: Path, on_progress: Optional[Callable[[int], None]] = None) -> EncryptionResult:
    key, mac_key, iv = os.urandom(32), os.urandom(32), os.urandom(16)
    encryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    padder = padding.PKCS7(128).padder()
    mac = hmac.new(mac_key, digestmod=hashlib.sha256)
    digest = hashlib.sha256()
    size = 0

    with open(src, "rb") as fin, open(dst, "wb") as fout:
        fout.write(b"\0" * 32)  # HMAC placeholder, filled in at the end
        fout.write(iv)
        mac.update(iv)
        while True:
            chunk = fin.read(CHUNK)
            if not chunk:
                break
            size += len(chunk)
            if on_progress:
                on_progress(len(chunk))
            digest.update(chunk)
            ct = encryptor.update(padder.update(chunk))
            fout.write(ct)
            mac.update(ct)
        ct = encryptor.update(padder.finalize()) + encryptor.finalize()
        fout.write(ct)
        mac.update(ct)
        tag = mac.digest()
        fout.seek(0)
        fout.write(tag)

    return EncryptionResult(
        encrypted_path=dst,
        size=size,
        size_encrypted=dst.stat().st_size,
        file_encryption_info={
            "encryptionKey": _b64(key),
            "macKey": _b64(mac_key),
            "initializationVector": _b64(iv),
            "mac": _b64(tag),
            "profileIdentifier": "ProfileVersion1",
            "fileDigest": _b64(digest.digest()),
            "fileDigestAlgorithm": "SHA256",
        },
    )


def decrypt_file(src: Path, dst: Path, info: dict) -> None:
    """Inverse of encrypt_file; used by tests to prove the format round-trips."""
    key = base64.b64decode(info["encryptionKey"])
    mac_key = base64.b64decode(info["macKey"])
    data = Path(src).read_bytes()
    tag, iv, ct = data[:32], data[32:48], data[48:]
    expected = hmac.new(mac_key, iv + ct, hashlib.sha256).digest()
    if not hmac.compare_digest(tag, expected):
        raise ValueError("HMAC mismatch")
    if base64.b64decode(info["initializationVector"]) != iv:
        raise ValueError("IV mismatch")
    decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    unpadder = padding.PKCS7(128).unpadder()
    plain = unpadder.update(decryptor.update(ct) + decryptor.finalize()) + unpadder.finalize()
    if _b64(hashlib.sha256(plain).digest()) != info["fileDigest"]:
        raise ValueError("digest mismatch")
    Path(dst).write_bytes(plain)
