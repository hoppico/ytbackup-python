"""YouTube-safe format (header version 3): frames, sampling, error correction.

A logical 160x90 grid is laid over the frame. Its first two rows carry the
frame number (5 copies + CRC-32); the area below carries the header (first 30
frames) or the payload in cells of `block` pixels. Payload bytes are
Reed-Solomon codewords interleaved over groups of 64 frames. See docs/FORMAT.md.
"""

from __future__ import annotations

import math
import struct
import zlib
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from itertools import repeat
from typing import BinaryIO, Callable

import numpy as np

from .common import Progress, YTBackupError
from .header import SIZE as HEADER_BYTES, Header
from .rs import N as RS_N, RsCodec

GRID_COLS, GRID_ROWS, TAG_ROWS = 160, 90, 2
HEADER_FRAMES = 30
GROUP_FRAMES = 64
PARITY = 64
MAX_HOURS = 11.98                   # YouTube rejects 12 hours and more
TAG_HEADER_FLAG = 0x80000000
TAG_BITS = 64
TAG_CELLS = GRID_COLS * TAG_ROWS
HEADER_BITS = HEADER_BYTES * 8
HEADER_CELLS = GRID_COLS * (GRID_ROWS - TAG_ROWS)
HEADER_COPIES = HEADER_CELLS // HEADER_BITS
SIZES = ((1280, 720), (1920, 1080), (2560, 1440), (3840, 2160))


def _noise(seed: int, count: int) -> np.ndarray:
    """splitmix64 stream (uint64)."""
    step = 0x9E3779B97F4A7C15
    start = (seed * step + 0xD1B54A32D192ED03) & 0xFFFFFFFFFFFFFFFF
    z = np.uint64(start) + np.arange(1, count + 1, dtype=np.uint64) * np.uint64(step)
    z = (z ^ (z >> np.uint64(30))) * np.uint64(0xBF58476D1CE4E5B9)
    z = (z ^ (z >> np.uint64(27))) * np.uint64(0x94D049BB133111EB)
    return z ^ (z >> np.uint64(31))


def _whitening(frame_bytes: int, index: int) -> np.ndarray:
    return _noise(index + 1, -(-frame_bytes // 8)).astype("<u8").view(np.uint8)[:frame_bytes]


TAG_MASK = (_noise(0x7461, TAG_CELLS) >> np.uint64(63)).astype(np.uint8)
HEADER_MASK = (_noise(0x6864, HEADER_CELLS) >> np.uint64(63)).astype(np.uint8)


def _tag_crc(value: int) -> int:
    return zlib.crc32(b"YTB3" + struct.pack("<I", value))


def _tag_cells(value: int) -> np.ndarray:
    bits = np.unpackbits(np.frombuffer(struct.pack(">II", value, _tag_crc(value)), np.uint8))
    return np.resize(bits, TAG_CELLS) ^ TAG_MASK


@dataclass
class Geometry:
    width: int
    height: int
    block: int
    parity: int = PARITY
    group: int = GROUP_FRAMES

    def __post_init__(self) -> None:
        w, h, b = self.width, self.height, self.block
        self.top = h // GRID_ROWS * TAG_ROWS
        if (w <= 0 or h <= 0 or b <= 0 or w % GRID_COLS or h % GRID_ROWS or w % b or (h - self.top) % b or
                not 2 <= self.parity <= 200 or not 1 <= self.group <= 4096):
            raise YTBackupError("Unsupported frame size, block size or error correction strength.")
        self.cols, self.rows = w // b, (h - self.top) // b
        self.frame_bytes = self.cols * self.rows // 8
        self.codewords = self.frame_bytes * self.group // RS_N
        self.group_data = self.codewords * (RS_N - self.parity)
        if not self.codewords:
            raise YTBackupError("The blocks are too large for this frame size.")

    def groups_for(self, payload: int) -> int:
        return -(-payload // self.group_data)

    def frames_for(self, payload: int) -> int:
        return self.groups_for(payload) * self.group


def snap(width: int, height: int, block: int) -> tuple[int, int, int]:
    """Nearest supported 16:9 size and the next block size that fits it."""
    width, height = min(SIZES, key=lambda s: abs(s[1] - height))
    for b in range(max(2, block), 65):
        try:
            Geometry(width, height, b)
            return width, height, b
        except YTBackupError:
            continue
    return width, height, 8


# ------------------------------------------------------------------- write --
def _paint(cells: np.ndarray, cell_w: int, cell_h: int, out: np.ndarray) -> None:
    lines = np.repeat(np.where(cells != 0, np.uint8(255), np.uint8(0)), cell_w, axis=1)
    out[:] = np.repeat(lines, cell_h, axis=0)


def write_frames(header: Header, payload: BinaryIO, write: Callable[[np.ndarray], None],
                 progress: Progress) -> int:
    """Streams the payload as gray frames; returns the number of frames."""
    g = Geometry(header.width, header.height, header.pixel_size, header.rs_parity, header.group_frames)
    total = HEADER_FRAMES + g.frames_for(header.payload_size)
    cw, ch = g.width // GRID_COLS, g.height // GRID_ROWS

    frame = np.zeros((g.height, g.width), np.uint8)
    _paint(_tag_cells(TAG_HEADER_FLAG).reshape(TAG_ROWS, GRID_COLS), cw, ch, frame[:g.top])
    bits = np.unpackbits(np.frombuffer(header.pack(), np.uint8))
    _paint((np.resize(bits, HEADER_CELLS) ^ HEADER_MASK).reshape(-1, GRID_COLS), cw, ch, frame[g.top:])
    for i in range(HEADER_FRAMES):
        write(frame)
        progress.report(i + 1, total, "Encoding video")

    rs = RsCodec(g.parity)
    group_bytes = g.frame_bytes * g.group
    batch = 16
    # one buffer is painted while ffmpeg takes the other one
    buffers = [np.zeros((batch, g.height, g.width), np.uint8) for _ in range(2)]

    def paint(frames: np.ndarray, slot: int, index: int, data: np.ndarray) -> None:
        cells = np.zeros(g.cols * g.rows, np.uint8)
        cells[: g.frame_bytes * 8] = np.unpackbits(data ^ _whitening(g.frame_bytes, index))
        _paint(_tag_cells(index).reshape(TAG_ROWS, GRID_COLS), cw, ch, frames[slot, :g.top])
        _paint(cells.reshape(g.rows, g.cols), g.block, g.block, frames[slot, g.top:])

    done = HEADER_FRAMES
    turn, writing = 0, None
    with ThreadPoolExecutor(max_workers=6) as pool, ThreadPoolExecutor(max_workers=1) as writer:
        for grp in range(g.groups_for(header.payload_size)):
            data = np.zeros((g.codewords, rs.data), np.uint8)
            chunk = np.frombuffer(payload.read(g.group_data), np.uint8)
            data.reshape(-1)[: chunk.size] = chunk
            code = np.concatenate([data, rs.remainder(data)], axis=1)
            stream = np.zeros(group_bytes, np.uint8)
            stream[: g.codewords * RS_N] = code.T.reshape(-1)  # interleaved
            stream = stream.reshape(g.group, g.frame_bytes)
            for first in range(0, g.group, batch):
                count = min(batch, g.group - first)
                index = grp * g.group + first
                frames, turn = buffers[turn], turn ^ 1
                list(pool.map(paint, repeat(frames), range(count), range(index, index + count),
                              stream[first:first + count]))
                if writing:
                    writing.result()
                writing = writer.submit(write, frames[:count])
                done += count
                progress.report(done, total, "Encoding video")
        if writing:
            writing.result()
    return done


# -------------------------------------------------------------------- read --
class CellSampler:
    """Mean brightness of cells laid over part of a frame of any size.

    Cell borders may fall inside pixels (a download at another resolution);
    then the outer 15% of each cell is skipped because scaling blurred it.
    """

    def __init__(self, frame_w: int, frame_h: int, top: float, cols: int, rows: int) -> None:
        self.cols, self.rows = cols, rows
        x, y = frame_w / cols, (frame_h - top * frame_h) / rows
        origin = top * frame_h
        self.exact = all(abs(v - round(v)) < 1e-9 for v in (x, y, origin))
        if self.exact:
            self.cw, self.ch, self.y0 = round(x), round(y), round(origin)
        else:
            self.wx = self._axis(frame_w, 0.0, cols).T
            wy = self._axis(frame_h, origin, rows)
            self.y0 = int(np.flatnonzero(wy.any(axis=0))[0])
            self.wy = wy[:, self.y0:]

    @staticmethod
    def _axis(size: int, origin: float, cells: int) -> np.ndarray:
        step = (size - origin) / cells
        exact = abs(step - round(step)) < 1e-9 and abs(origin - round(origin)) < 1e-9
        inset = 0.0 if exact else 0.15 * step
        w = np.zeros((cells, size), np.float32)
        for i in range(cells):
            a, b = origin + i * step + inset, origin + (i + 1) * step - inset
            for p in range(math.floor(a + 1e-9), min(size - 1, math.ceil(b - 1e-9) - 1) + 1):
                w[i, p] = min(b, p + 1.0) - max(a, float(p))
        return w / w.sum(axis=1, keepdims=True)

    def run(self, frame: np.ndarray) -> np.ndarray:
        if self.exact:
            area = frame[self.y0:self.y0 + self.rows * self.ch]
            lines = area.reshape(self.rows, self.ch, -1).sum(axis=1, dtype=np.uint16)
            sums = lines.reshape(self.rows, self.cols, self.cw).sum(axis=2, dtype=np.uint32)
            return sums.reshape(-1).astype(np.float32) / (self.cw * self.ch)
        lines = self.wy @ frame[self.y0:self.y0 + self.wy.shape[1]].astype(np.float32)
        return (lines @ self.wx).reshape(-1)


def _center(v: np.ndarray) -> np.ndarray:
    """Signed values around the frame's own black/white threshold."""
    t = float(v.mean())
    low = v < t
    if low.any() and not low.all():
        t = (float(v[low].mean()) + float(v[~low].mean())) / 2
    return v - t


def _read_tag(cells: np.ndarray) -> int | None:
    v = _center(cells)
    votes = np.where(TAG_MASK != 0, -v, v).reshape(-1, TAG_BITS).sum(axis=0)
    value, crc = struct.unpack(">II", np.packbits(votes > 0).tobytes())
    return value if crc == _tag_crc(value) else None


@dataclass
class Stats:
    frames_seen: int = 0
    frames_missing: int = 0
    codewords: int = 0
    failed: int = 0
    corrected: int = 0
    worst: int = 0

    @property
    def damage(self) -> float:
        return self.corrected / (self.codewords * RS_N) if self.codewords else 0.0


class Reader:
    """Reads a YouTube-safe video from raw gray frames."""

    def __init__(self, width: int, height: int, readinto: Callable[[np.ndarray], int]) -> None:
        self.w, self.h, self._readinto = width, height, readinto
        self.header: Header | None = None
        self._tag = CellSampler(width, height * TAG_ROWS // GRID_ROWS, 0.0, GRID_COLS, TAG_ROWS)
        self._strip = TAG_ROWS / GRID_ROWS

    def find_header(self) -> bool:
        """False = some other kind of video."""
        if self.w < GRID_COLS or self.h < GRID_ROWS:
            return False
        sampler = CellSampler(self.w, self.h, self._strip, GRID_COLS, GRID_ROWS - TAG_ROWS)
        frame = np.zeros((self.h, self.w), np.uint8)
        soft = np.zeros(HEADER_BITS, np.float64)
        hits = 0
        for f in range(90):
            if (f == 15 and not hits) or self._readinto(frame) != frame.nbytes:
                break
            value = _read_tag(self._tag.run(frame))
            if value is None:
                continue
            hits += 1
            if value != TAG_HEADER_FLAG:
                break  # the payload started
            v = _center(sampler.run(frame))
            v = np.where(HEADER_MASK != 0, -v, v)[: HEADER_BITS * HEADER_COPIES]
            soft += v.reshape(HEADER_COPIES, HEADER_BITS).sum(axis=0)
            header = Header.unpack(np.packbits(soft > 0).tobytes())
            if header and header.youtube:
                self.header = header
                return True
        if hits:
            raise YTBackupError("This is a YTBackup video, but its header is too damaged to read. "
                                "Download it again at a higher quality.")
        return False

    def read_payload(self, sink: Callable[[bytes], None], progress: Progress) -> Stats:
        h = self.header
        assert h is not None
        g = Geometry(h.width, h.height, h.pixel_size, h.rs_parity, h.group_frames)
        rs = RsCodec(g.parity)
        sampler = CellSampler(self.w, self.h, self._strip, g.cols, g.rows)
        groups, stats = g.groups_for(h.payload_size), Stats()
        total = groups * g.group
        left = h.payload_size
        data = np.zeros((g.group, g.frame_bytes), np.uint8)
        trust = np.zeros((g.group, g.frame_bytes), np.uint8)
        have = np.zeros(g.group, bool)
        frame_of_byte = np.arange(g.codewords * RS_N).reshape(RS_N, g.codewords).T // g.frame_bytes

        def finish_group() -> None:
            nonlocal left
            used = g.codewords * RS_N
            code = data.reshape(-1)[:used].reshape(RS_N, g.codewords).T.copy()
            lost = ~have[frame_of_byte]
            fixed = rs.decode(code, lost)
            failed = np.flatnonzero(fixed < 0)
            if failed.size:
                # Retry with the least reliable bytes declared as erasures: an
                # erasure costs half of what an unknown error costs.
                rel = trust.reshape(-1)[:used].reshape(RS_N, g.codewords).T.astype(np.int64)
                order = np.argsort(np.where(lost, 1 << 20, rel), axis=1, kind="stable")
                extra = g.parity // 4
                while failed.size and extra <= g.parity * 3 // 4:
                    todo = failed[lost[failed].sum(axis=1) + extra <= g.parity * 3 // 4]
                    if not todo.size:
                        break
                    erased = lost[todo].copy()
                    np.put_along_axis(erased, order[todo, :extra], True, axis=1)
                    trial = code[todo]
                    fixed[todo] = rs.decode(trial, erased)
                    code[todo] = trial
                    failed = np.flatnonzero(fixed < 0)
                    extra += max(1, g.parity // 8)
            used_words = min(g.codewords, -(-left // rs.data))
            fixed = fixed[:used_words]
            stats.codewords += used_words
            stats.failed += int((fixed < 0).sum())
            stats.corrected += int(fixed[fixed > 0].sum())
            stats.worst = max(stats.worst, int(fixed.max(initial=0)))
            stats.frames_missing += int((~have).sum())
            piece = code[:, : rs.data].tobytes()[:left]
            sink(piece)
            left -= len(piece)
            have[:] = False
            data[:] = 0
            trust[:] = 0

        def sample(frame: np.ndarray):
            tag = _read_tag(self._tag.run(frame))
            if tag is not None and tag & TAG_HEADER_FLAG:
                return tag, None, None
            v = _center(sampler.run(frame))[: g.frame_bytes * 8]
            weakest = np.abs(v).reshape(-1, 8).min(axis=1)
            return tag, np.packbits(v > 0), np.minimum(weakest, 255).astype(np.uint8)

        batch = 16
        buffers = [np.zeros((batch, self.h, self.w), np.uint8) for _ in range(2)]
        group, expected, started = 0, 0, False
        with ThreadPoolExecutor(max_workers=6) as pool, ThreadPoolExecutor(max_workers=1) as reading:
            pending = reading.submit(self._readinto, buffers[0])
            turn = 0
            while group < groups:
                progress.check()
                count = pending.result() // (self.h * self.w)
                if not count:
                    break
                frames = buffers[turn]
                turn ^= 1
                pending = reading.submit(self._readinto, buffers[turn])
                for tag, packed, weakest in pool.map(sample, frames[:count]):
                    if group >= groups:
                        break
                    if tag is not None:
                        if tag & TAG_HEADER_FLAG or tag < expected or tag >= total:
                            continue  # header, duplicate or trailing junk
                        expected = tag
                    elif not started:
                        continue
                    started = True
                    if expected >= total:
                        break
                    while group < expected // g.group:
                        finish_group()
                        group += 1
                    slot = expected % g.group
                    data[slot] = packed ^ _whitening(g.frame_bytes, expected)
                    trust[slot] = weakest
                    have[slot] = True
                    expected += 1
                    stats.frames_seen += 1
                    if slot + 1 == g.group:
                        finish_group()
                        group += 1
                progress.report(min(expected, total), total, "Reading video")
                if count < batch:
                    break
            while group < groups:
                finish_group()
                group += 1
        return stats
