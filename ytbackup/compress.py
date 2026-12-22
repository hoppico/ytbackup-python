"""Lossless compression before encoding: LZMS (part of Windows) or DEFLATE."""

from __future__ import annotations

import ctypes
import hashlib
import os
import struct
import sys
import zlib
from concurrent.futures import ThreadPoolExecutor

from .common import Progress, YTBackupError
from .header import DEFLATE, LZMS

_CHUNK = 32 << 20
_ALGORITHM_LZMS = 5
_BLOCK_SIZE = 1


def _cabinet():
    if sys.platform != "win32":
        return None
    try:
        dll = ctypes.WinDLL("cabinet", use_last_error=True)
        p, size = ctypes.c_void_p, ctypes.c_size_t
        dll.CreateCompressor.argtypes = [ctypes.c_uint32, p, ctypes.POINTER(p)]
        dll.CreateDecompressor.argtypes = [ctypes.c_uint32, p, ctypes.POINTER(p)]
        dll.SetCompressorInformation.argtypes = [p, ctypes.c_int, p, size]
        for fn in (dll.Compress, dll.Decompress):
            fn.argtypes = [p, p, size, p, size, ctypes.POINTER(size)]
        dll.CloseCompressor.argtypes = dll.CloseDecompressor.argtypes = [p]
        return dll
    except (OSError, AttributeError):
        return None


_dll = _cabinet()
HAVE_LZMS = _dll is not None


def _lzms_pack(raw: bytes) -> bytes:
    """Compressed chunk, or the input itself when it does not shrink."""
    handle = ctypes.c_void_p()
    if not _dll.CreateCompressor(_ALGORITHM_LZMS, None, ctypes.byref(handle)):
        return raw
    try:
        block = ctypes.c_uint32(_CHUNK)
        _dll.SetCompressorInformation(handle, _BLOCK_SIZE, ctypes.byref(block), 4)
        out = ctypes.create_string_buffer(len(raw))
        n = ctypes.c_size_t()
        if _dll.Compress(handle, raw, len(raw), out, len(raw), ctypes.byref(n)) and n.value < len(raw):
            return ctypes.string_at(out, n.value)
        return raw
    finally:
        _dll.CloseCompressor(handle)


def _lzms_unpack(packed: bytes, size: int) -> bytes:
    handle = ctypes.c_void_p()
    if not _dll.CreateDecompressor(_ALGORITHM_LZMS, None, ctypes.byref(handle)):
        raise YTBackupError("LZMS is not available on this Windows version.")
    try:
        out = ctypes.create_string_buffer(size)
        n = ctypes.c_size_t(size)
        if not _dll.Decompress(handle, packed, len(packed), out, size, ctypes.byref(n)) or n.value != size:
            raise YTBackupError("The compressed data is corrupted.")
        return ctypes.string_at(out, size)
    finally:
        _dll.CloseDecompressor(handle)


def compress_file(src: str, dst: str, method: int, progress: Progress) -> int:
    total, done = os.path.getsize(src), 0
    stage = "Compressing source"
    with open(src, "rb") as fin, open(dst, "wb") as fout:
        if method == LZMS:
            threads = max(1, min(4, (os.cpu_count() or 2) // 2))
            with ThreadPoolExecutor(threads) as pool:
                while True:
                    progress.report(done, total, stage)
                    batch = [c for c in (fin.read(_CHUNK) for _ in range(threads)) if c]
                    if not batch:
                        break
                    for raw, packed in zip(batch, pool.map(_lzms_pack, batch)):
                        fout.write(struct.pack("<II", len(raw), len(packed)))
                        fout.write(packed)
                        done += len(raw)
        else:
            z = zlib.compressobj(9)
            while chunk := fin.read(4 << 20):
                fout.write(z.compress(chunk))
                done += len(chunk)
                progress.report(done, total, stage)
            fout.write(z.flush())
    return os.path.getsize(dst)


def decompress_file(src: str, dst: str, method: int, progress: Progress) -> bytes:
    """Writes the original file and returns its SHA-256."""
    sha, total = hashlib.sha256(), os.path.getsize(src)
    stage = "Decompressing"
    with open(src, "rb") as fin, open(dst, "wb") as fout:
        if method == LZMS:
            if not HAVE_LZMS:
                raise YTBackupError("This video was compressed with LZMS, which only Windows can open. "
                                    "Decode it on a Windows PC.")
            while head := fin.read(8):
                size, packed_size = struct.unpack("<II", head) if len(head) == 8 else (0, 0)
                if not 0 < size <= _CHUNK or not 0 < packed_size <= size:
                    raise YTBackupError("The compressed data is corrupted.")
                packed = fin.read(packed_size)
                if len(packed) != packed_size:
                    raise YTBackupError("The compressed data is incomplete.")
                raw = packed if packed_size == size else _lzms_unpack(packed, size)
                fout.write(raw)
                sha.update(raw)
                progress.report(fin.tell(), total, stage)
        elif method == DEFLATE:
            z = zlib.decompressobj()
            try:
                while chunk := fin.read(1 << 20):
                    raw = z.decompress(chunk)
                    fout.write(raw)
                    sha.update(raw)
                    progress.report(fin.tell(), total, stage)
                raw = z.flush()
            except zlib.error as e:
                raise YTBackupError(f"The compressed data is corrupted ({e}).") from e
            fout.write(raw)
            sha.update(raw)
            if not z.eof:
                raise YTBackupError("The compressed data is incomplete.")
        else:
            raise YTBackupError("Unknown compression method.")
    return sha.digest()
