"""Classic format (header version 2): one block per bit, optional Hamming(7,4).

Dense and quick, but only for local files: YouTube's re-encode destroys it.
"""

from __future__ import annotations

import math
from typing import BinaryIO, Callable

import numpy as np

from .common import Progress
from .header import SIZE as HEADER_BYTES, Header

HEADER_BLOCK = 4
HEADER_CODED_BITS = HEADER_BYTES * 14


def _build_tables() -> tuple[np.ndarray, np.ndarray]:
    nibbles = np.arange(16)
    d0, d1, d2, d3 = ((nibbles >> s) & 1 for s in (3, 2, 1, 0))
    word = np.stack([d0 ^ d1 ^ d3, d0 ^ d2 ^ d3, d0, d1 ^ d2 ^ d3, d1, d2, d3], axis=1).astype(np.uint8)
    encode = np.concatenate([np.repeat(word, 16, axis=0), np.tile(word, (16, 1))], axis=1)
    # 7 received bits -> 4 data bits after repairing one flipped bit
    bits = (np.arange(128)[:, None] >> np.arange(6, -1, -1)) & 1
    syndrome = ((bits[:, 0] ^ bits[:, 2] ^ bits[:, 4] ^ bits[:, 6]) +
                2 * (bits[:, 1] ^ bits[:, 2] ^ bits[:, 5] ^ bits[:, 6]) +
                4 * (bits[:, 3] ^ bits[:, 4] ^ bits[:, 5] ^ bits[:, 6]))
    rows = np.flatnonzero(syndrome)
    bits[rows, syndrome[rows] - 1] ^= 1
    nibble = bits[:, 2] * 8 + bits[:, 4] * 4 + bits[:, 5] * 2 + bits[:, 6]
    pair = (nibble[:, None] * 16 + nibble[None, :]).reshape(-1).astype(np.uint8)
    return encode, pair


ENCODE_TABLE, PAIR_TABLE = _build_tables()  # (256, 14) bits / 16384 bytes

# 16-color palette: 4 brightness levels x 4 chroma directions, Gray coded
_GRAY = np.array([0, 1, 3, 2])
PALETTE = np.array([[(16, 89, 162, 235)[_GRAY[v & 3]], *((188, 188), (178, 68), (68, 68), (68, 188))[_GRAY[v >> 2]]]
                    for v in range(16)], np.uint8)


def hamming_encode(data: np.ndarray) -> np.ndarray:
    return ENCODE_TABLE[data].reshape(-1)


def hamming_decode(bits: np.ndarray) -> np.ndarray:
    packed = np.packbits(bits.reshape(-1, 14), axis=1)
    return PAIR_TABLE[(packed[:, 0].astype(np.int32) << 6) | (packed[:, 1] >> 2)]


def snap(width: int, height: int, block: int) -> tuple[int, int]:
    step = math.lcm(block, 16)
    return -(-width // step) * step, -(-height // step) * step


def header_frames(width: int, height: int) -> int:
    per_frame = (width // HEADER_BLOCK) * (height // HEADER_BLOCK)
    return -(-HEADER_CODED_BITS // per_frame)


def bits_per_frame(h: Header) -> int:
    return (h.width // h.pixel_size) * (h.height // h.pixel_size) * (4 if h.color else 1)


def payload_frames(h: Header) -> int:
    return -(-h.payload_size * (14 if h.ecc else 8) // bits_per_frame(h))


def frame_size(h: Header) -> int:
    return h.width * h.height * 3 // 2 if h.color else h.width * h.height


def _expand(bits: np.ndarray, width: int, height: int, block: int) -> np.ndarray:
    cells = bits.reshape(-1, height // block, width // block) * np.uint8(255)
    return np.repeat(np.repeat(cells, block, axis=2), block, axis=1)


def _expand_color(bits: np.ndarray, h: Header) -> np.ndarray:
    rows, cols, half = h.height // h.pixel_size, h.width // h.pixel_size, h.pixel_size // 2
    values = (np.packbits(bits.reshape(-1, 4), axis=1)[:, 0] >> 4).reshape(-1, rows, cols)
    yuv = PALETTE[values]
    n = values.shape[0]
    planes = [np.repeat(np.repeat(yuv[..., p], b, axis=2), b, axis=1).reshape(n, -1)
              for p, b in ((0, h.pixel_size), (1, half), (2, half))]
    return np.concatenate(planes, axis=1)


def _cell_sums(plane: np.ndarray, block: int) -> np.ndarray:
    n, height, width = plane.shape
    lines = plane.reshape(n, height // block, block, width).sum(axis=2, dtype=np.uint16)
    return lines.reshape(n, height // block, width // block, block).sum(axis=3, dtype=np.uint32)


def sample(frames: np.ndarray, width: int, height: int, block: int) -> np.ndarray:
    return (_cell_sums(frames.reshape(-1, height, width), block) > 128 * block * block).astype(np.uint8).reshape(-1)


def _sample_color(frames: np.ndarray, h: Header) -> np.ndarray:
    n, luma, half = frames.shape[0], h.width * h.height, h.pixel_size // 2
    chroma = luma // 4
    parts = ((frames[:, :luma].reshape(n, h.height, h.width), h.pixel_size),
             (frames[:, luma:luma + chroma].reshape(n, h.height // 2, h.width // 2), half),
             (frames[:, luma + chroma:].reshape(n, h.height // 2, h.width // 2), half))
    mean = np.stack([(_cell_sums(p, b) // (b * b)).astype(np.int32) for p, b in parts], axis=-1)
    distance = ((mean[..., None, :] - PALETTE.astype(np.int32)) ** 2).sum(axis=-1)
    values = distance.argmin(axis=-1).astype(np.uint8).reshape(-1, 1)
    return np.unpackbits(values, axis=1)[:, 4:].reshape(-1)


def write_frames(h: Header, payload: BinaryIO, write: Callable[[np.ndarray], None], progress: Progress) -> int:
    per_frame = bits_per_frame(h)
    n_header = header_frames(h.width, h.height) if h.in_pixels else 0
    total = n_header + payload_frames(h)
    if n_header:
        cells = np.zeros(n_header * (h.width // HEADER_BLOCK) * (h.height // HEADER_BLOCK), np.uint8)
        cells[:HEADER_CODED_BITS] = hamming_encode(np.frombuffer(h.pack(), np.uint8))
        frames = _expand(cells, h.width, h.height, HEADER_BLOCK)
        if h.color:
            neutral = np.full((n_header, h.width * h.height // 2), 128, np.uint8)
            frames = np.concatenate([frames.reshape(n_header, -1), neutral], axis=1)
        write(frames)
    done = n_header
    batch = max(1, min(32, (32 << 20) // frame_size(h)))
    pending = np.empty(0, np.uint8)
    while done < total:
        count = min(batch, total - done)
        need = count * per_frame
        while pending.size < need:
            chunk = np.frombuffer(payload.read(max(1, (need - pending.size) // (14 if h.ecc else 8) + 1)), np.uint8)
            if not chunk.size:
                pending = np.concatenate([pending, np.zeros(need - pending.size, np.uint8)])
                break
            pending = np.concatenate([pending, hamming_encode(chunk) if h.ecc else np.unpackbits(chunk)])
        bits, pending = pending[:need], pending[need:]
        write(_expand_color(bits, h) if h.color else _expand(bits, h.width, h.height, h.pixel_size))
        done += count
        progress.report(done, total, "Encoding video")
    return total


def read_header(frames: np.ndarray, width: int, height: int) -> Header | None:
    """Header from the first gray frame(s)."""
    bits = sample(frames, width, height, HEADER_BLOCK)
    if bits.size < HEADER_CODED_BITS:
        return None
    h = Header.unpack(hamming_decode(bits[:HEADER_CODED_BITS]).tobytes())
    return h if h and not h.youtube and (h.width, h.height) == (width, height) else None


def read_payload(h: Header, readinto: Callable[[np.ndarray], int], sink: Callable[[bytes], None],
                 progress: Progress) -> int:
    """Reads the frames after the header; returns the number of payload bytes found."""
    total, size = payload_frames(h), frame_size(h)
    batch = max(1, min(32, (32 << 20) // size))
    buffer = np.zeros((batch, size), np.uint8)
    pending = np.empty(0, np.uint8)
    left, done, unit = h.payload_size, 0, 14 if h.ecc else 8
    while done < total and left:
        view = buffer[: min(batch, total - done)]
        count = readinto(view) // size
        if not count:
            break
        frames = view[:count]
        bits = _sample_color(frames, h) if h.color else sample(frames, h.width, h.height, h.pixel_size)
        pending = np.concatenate([pending, bits])
        whole = pending.size // unit * unit
        part, pending = pending[:whole], pending[whole:]
        piece = (hamming_decode(part) if h.ecc else np.packbits(part)).tobytes()[:left]
        sink(piece)
        left -= len(piece)
        done += count
        progress.report(done, total, "Reading video")
        if count < view.shape[0]:
            break
    return h.payload_size - left
