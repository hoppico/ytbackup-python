"""The 420-byte header stored in the pixels, the MP4 comment and the sidecar."""

from __future__ import annotations

import base64
import binascii
import json
import os
import struct
import zlib
from dataclasses import dataclass

MAGIC = b"YTBACKUP"
SIZE = 420
VERSION_CLASSIC = 2
VERSION_YOUTUBE = 3

FLAG_ECC, FLAG_SHA, FLAG_HEADER, FLAG_DEFLATE, FLAG_COLOR, FLAG_ENC = 1, 2, 4, 8, 16, 32
RAW, DEFLATE, LZMS = 0, 1, 2
METHOD_NAMES = {RAW: "none", DEFLATE: "deflate", LZMS: "lzms"}

OLD_PYTHON_PREFIX = "YTBackup:"  # comment tag of the first Python version


@dataclass
class Header:
    version: int = VERSION_CLASSIC
    ecc: bool = False
    in_pixels: bool = True          # header frames are part of the video
    color: bool = False             # 16-color palette (classic format only)
    encrypted: bool = False
    pixel_size: int = 4
    width: int = 0
    height: int = 0
    fps: int = 30
    data_bits: int = 0              # original file size in bits
    coded_bits: int = 0
    method: int = RAW
    payload_size: int = 0           # bytes actually coded
    name: str = ""
    sha256: bytes = b""             # of the original file, empty = unknown
    rs_parity: int = 0
    group_frames: int = 0
    enc_salt: bytes = bytes(16)
    enc_nonce: bytes = bytes(16)
    enc_tag: bytes = bytes(32)

    @property
    def youtube(self) -> bool:
        return self.version == VERSION_YOUTUBE

    @property
    def file_size(self) -> int:
        return self.data_bits // 8

    # ------------------------------------------------------------ binary --
    def pack(self) -> bytes:
        flags = ((FLAG_ECC if self.ecc else 0) | (FLAG_SHA if self.sha256 else 0) |
                 (FLAG_HEADER if self.in_pixels else 0) | (FLAG_DEFLATE if self.method == DEFLATE else 0) |
                 (FLAG_COLOR if self.color else 0) | (FLAG_ENC if self.encrypted else 0))
        name = self.name.encode("utf-8")[:255]
        out = bytearray(SIZE)
        struct.pack_into("<8s4B3I2QH", out, 0, MAGIC, self.version, flags, self.pixel_size,
                         self.rs_parity if self.youtube else 0, self.width, self.height, self.fps,
                         self.data_bits, self.coded_bits, len(name))
        out[42:42 + len(name)] = name
        out[298:330] = self.sha256 or bytes(32)
        struct.pack_into("<IQ", out, 330, self.method, self.payload_size)
        struct.pack_into("<I", out, 342, zlib.crc32(out[:342]))
        if self.youtube:
            struct.pack_into("<H", out, 346, self.group_frames)
        if self.encrypted:
            out[352:416] = self.enc_salt + self.enc_nonce + self.enc_tag
        struct.pack_into("<I", out, 416, zlib.crc32(out[346:416]))
        return bytes(out)

    @classmethod
    def unpack(cls, raw: bytes) -> "Header | None":
        """None when the bytes are not an intact header."""
        if len(raw) < SIZE or raw[:8] != MAGIC or zlib.crc32(raw[:342]) != struct.unpack_from("<I", raw, 342)[0]:
            return None
        (_, version, flags, block, parity, width, height, fps, data_bits, coded_bits,
         name_len) = struct.unpack_from("<8s4B3I2QH", raw, 0)
        method, payload = struct.unpack_from("<IQ", raw, 330)
        extension_ok = zlib.crc32(raw[346:416]) == struct.unpack_from("<I", raw, 416)[0]
        youtube, encrypted = version == VERSION_YOUTUBE, bool(flags & FLAG_ENC)
        if (not 1 <= version <= VERSION_YOUTUBE or name_len > 255 or method > LZMS or not 1 <= block <= 64 or
                not 0 < width <= 65536 or not 0 < height <= 65536 or not 0 < fps <= 1000 or
                (not youtube and (width % block or height % block)) or
                ((youtube or encrypted) and not extension_ok)):
            return None
        h = cls(version=version, ecc=bool(flags & FLAG_ECC), in_pixels=bool(flags & FLAG_HEADER),
                color=bool(flags & FLAG_COLOR), encrypted=encrypted, pixel_size=block, width=width,
                height=height, fps=fps, data_bits=data_bits, coded_bits=coded_bits, method=method,
                payload_size=payload or (data_bits + 7) // 8,
                name=raw[42:42 + name_len].decode("utf-8", "replace"),
                sha256=bytes(raw[298:330]) if flags & FLAG_SHA else b"")
        if youtube:
            h.rs_parity, h.group_frames = parity, struct.unpack_from("<H", raw, 346)[0]
        if encrypted:
            h.enc_salt, h.enc_nonce, h.enc_tag = raw[352:368], raw[368:384], raw[384:416]
        return h

    # ------------------------------------------------- MP4 comment tag ----
    def to_comment(self) -> str:
        return base64.b64encode(self.pack()).decode("ascii")

    @classmethod
    def from_comment(cls, text: str) -> "Header | None":
        text = text.strip()
        try:
            if text.startswith(OLD_PYTHON_PREFIX):
                token = text[len(OLD_PYTHON_PREFIX):]
                raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
                return cls._from_dict(json.loads(raw.decode("utf-8")))
            return cls.unpack(base64.b64decode(text, validate=True))
        except (ValueError, KeyError, TypeError, binascii.Error):
            return None

    # -------------------------------------------------- sidecar (.json) ---
    def save_sidecar(self, video_path: str) -> str:
        data = {"width": self.width, "height": self.height, "pixel_size": self.pixel_size, "fps": self.fps,
                "total_data_bits": self.data_bits, "total_coded_bits": self.coded_bits, "ecc": self.ecc,
                "original_name": self.name}
        if self.sha256:
            data["sha256"] = self.sha256.hex()
        data.update(compress=METHOD_NAMES[self.method], payload_bytes=self.payload_size,
                    ytbackup_header=self.in_pixels)
        for key, value in (("youtube_safe", self.youtube), ("color", self.color), ("enc", self.encrypted)):
            if value:
                data[key] = True
        path = sidecar_path(video_path)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        return path

    @classmethod
    def load_sidecar(cls, video_path: str) -> "Header | None":
        try:
            with open(sidecar_path(video_path), encoding="utf-8") as f:
                data = json.load(f)
            # YouTube-safe videos are read from their own pixels only
            return None if data.get("youtube_safe") else cls._from_dict(data)
        except (OSError, ValueError, KeyError, TypeError):
            return None

    @classmethod
    def _from_dict(cls, d: dict) -> "Header | None":
        bits = int(d.get("total_data_bits", 0))
        h = cls(width=int(d["width"]), height=int(d["height"]), pixel_size=int(d.get("pixel_size", 4)),
                fps=int(d.get("fps", 0)) or 30, data_bits=bits, coded_bits=int(d.get("total_coded_bits", 0)),
                ecc=bool(d.get("ecc")), in_pixels=bool(d.get("ytbackup_header")), color=bool(d.get("color")),
                encrypted=bool(d.get("enc")), method=DEFLATE if d.get("compress") == "deflate" else RAW,
                payload_size=int(d.get("payload_bytes", 0)) or (bits + 7) // 8,
                name=str(d.get("original_name", "")), sha256=bytes.fromhex(d.get("sha256", "")))
        if h.pixel_size < 1 or h.width < 1 or h.height < 1 or h.width % h.pixel_size or h.height % h.pixel_size:
            return None
        return h


def sidecar_path(video_path: str) -> str:
    return os.fspath(video_path) + ".meta.json"
