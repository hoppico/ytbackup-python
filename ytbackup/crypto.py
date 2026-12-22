"""Password protection: AES-256-CTR with a PBKDF2-HMAC-SHA256 key.

The encrypted payload is salt(16) + nonce(16) + SHA-256 of the plaintext(32)
followed by the ciphertext. AES comes from Windows CNG; on other systems the
`cryptography` package is used.
"""

from __future__ import annotations

import ctypes
import hashlib
import hmac
import os
import sys

import numpy as np

from .common import Progress, YTBackupError
from .header import Header

ITERATIONS = 200_000
PROLOGUE = 64
_CHUNK = 4 << 20  # a multiple of 16, so every chunk starts on a counter block


class _CngEcb:
    def __init__(self, key: bytes) -> None:
        self._dll = dll = ctypes.WinDLL("bcrypt")
        p, u = ctypes.c_void_p, ctypes.c_uint32
        dll.BCryptOpenAlgorithmProvider.argtypes = [ctypes.POINTER(p), ctypes.c_wchar_p, ctypes.c_wchar_p, u]
        dll.BCryptSetProperty.argtypes = [p, ctypes.c_wchar_p, p, u, u]
        dll.BCryptGenerateSymmetricKey.argtypes = [p, ctypes.POINTER(p), p, u, p, u, u]
        dll.BCryptEncrypt.argtypes = [p, p, u, p, p, u, p, u, ctypes.POINTER(u), u]
        dll.BCryptDestroyKey.argtypes = [p]
        dll.BCryptCloseAlgorithmProvider.argtypes = [p, u]
        self._alg, self._key = p(), p()
        mode = ctypes.create_unicode_buffer("ChainingModeECB")
        if (dll.BCryptOpenAlgorithmProvider(ctypes.byref(self._alg), "AES", None, 0) or
                dll.BCryptSetProperty(self._alg, "ChainingMode", mode, ctypes.sizeof(mode), 0) or
                dll.BCryptGenerateSymmetricKey(self._alg, ctypes.byref(self._key), None, 0, key, len(key), 0)):
            raise YTBackupError("AES is not available.")

    def encrypt(self, blocks: np.ndarray) -> np.ndarray:
        out = np.empty_like(blocks)
        n = ctypes.c_uint32()
        if self._dll.BCryptEncrypt(self._key, blocks.ctypes.data, blocks.nbytes, None, None, 0, out.ctypes.data,
                                   out.nbytes, ctypes.byref(n), 0) or n.value != blocks.nbytes:
            raise YTBackupError("AES encryption failed.")
        return out

    def close(self) -> None:
        self._dll.BCryptDestroyKey(self._key)
        self._dll.BCryptCloseAlgorithmProvider(self._alg, 0)


class _PackageEcb:
    def __init__(self, key: bytes) -> None:
        try:
            from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        except ImportError as e:
            raise YTBackupError("Passwords need the 'cryptography' package on this system.") from e
        self._enc = Cipher(algorithms.AES(key), modes.ECB()).encryptor()

    def encrypt(self, blocks: np.ndarray) -> np.ndarray:
        return np.frombuffer(self._enc.update(blocks.tobytes()), np.uint8)

    def close(self) -> None:
        pass


class AesCtr:
    """AES-256-CTR with a 128-bit big-endian counter."""

    def __init__(self, key: bytes, nonce: bytes) -> None:
        self._ecb = _CngEcb(key) if sys.platform == "win32" else _PackageEcb(key)
        self._counter = int.from_bytes(nonce, "big")

    def apply(self, data: bytes) -> bytes:
        """Encrypts or decrypts; only the last call may end inside a block."""
        n = -(-len(data) // 16)
        low = self._counter & 0xFFFFFFFFFFFFFFFF
        high = self._counter >> 64
        first = min(n, (1 << 64) - low)  # blocks before the low half wraps
        blocks = np.empty((n, 2), ">u8")
        blocks[:first, 0] = high
        blocks[first:, 0] = (high + 1) & 0xFFFFFFFFFFFFFFFF
        blocks[:, 1] = np.uint64(low) + np.arange(n, dtype=np.uint64)
        self._counter = (self._counter + n) % (1 << 128)
        stream = self._ecb.encrypt(blocks.view(np.uint8).reshape(-1))
        return (np.frombuffer(data, np.uint8) ^ stream[: len(data)]).tobytes()

    def close(self) -> None:
        self._ecb.close()


def _key(password: str, salt: bytes) -> bytes:
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, ITERATIONS, 32)


def encrypt_file(src: str, dst: str, password: str, header: Header, progress: Progress) -> None:
    """Writes the encrypted payload and fills the header's encryption fields."""
    salt, nonce = os.urandom(16), os.urandom(16)
    total, sha = os.path.getsize(src), hashlib.sha256()
    ctr = AesCtr(_key(password, salt), nonce)
    try:
        with open(src, "rb") as fin, open(dst, "wb") as fout:
            fout.write(salt + nonce + bytes(32))
            while chunk := fin.read(_CHUNK):
                sha.update(chunk)
                fout.write(ctr.apply(chunk))
                progress.report(fin.tell(), total, "Encrypting payload")
            fout.seek(32)
            fout.write(sha.digest())
    finally:
        ctr.close()
    header.encrypted = True
    header.enc_salt, header.enc_nonce, header.enc_tag = salt, nonce, sha.digest()


def decrypt_file(src: str, dst: str, password: str, header: Header, progress: Progress) -> None:
    total, sha = os.path.getsize(src), hashlib.sha256()
    with open(src, "rb") as fin, open(dst, "wb") as fout:
        prologue = fin.read(PROLOGUE)
        if len(prologue) < PROLOGUE:
            raise YTBackupError("The encrypted data is incomplete.")
        tag = prologue[32:]
        # settings that came from a sidecar file do not contain these fields
        if any(header.enc_tag) and prologue != header.enc_salt + header.enc_nonce + header.enc_tag:
            raise YTBackupError("The encrypted data does not match the video header.")
        ctr = AesCtr(_key(password, prologue[:16]), prologue[16:32])
        try:
            while chunk := fin.read(_CHUNK):
                plain = ctr.apply(chunk)
                sha.update(plain)
                fout.write(plain)
                progress.report(fin.tell(), total, "Decrypting payload")
        finally:
            ctr.close()
    if not hmac.compare_digest(sha.digest(), tag):
        raise YTBackupError("Wrong password.")
