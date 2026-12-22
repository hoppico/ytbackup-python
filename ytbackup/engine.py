"""Encode, decode and inspect: the public API of the package."""

from __future__ import annotations

import hashlib
import os
import time
from dataclasses import dataclass, field, replace

import numpy as np

from . import classic, compress, crypto, ffmpeg as ff, robust
from .common import (Cancelled, Progress, Unsuitable, YTBackupError, fmt_bytes, remove_quietly, sanitize_file_name,
                     unique_path)
from .header import DEFLATE, LZMS, RAW, VERSION_CLASSIC, VERSION_YOUTUBE, Header, sidecar_path

LOCAL_WARNING = ("Local only: do not upload this video. YouTube would destroy the file inside it. "
                 "For YouTube, encode the file again with a YouTube profile.")


@dataclass(frozen=True)
class Profile:
    key: str
    title: str
    tag: str
    description: str
    youtube: bool
    codec: str
    block: int
    ecc: bool
    crf: int
    fps: int
    size_factor: float  # video bytes per payload byte, measured on random data


PROFILES = {p.key: p for p in (
    Profile("youtube", "YouTube", "RECOMMENDED", "Fast, uses the GPU. Nearly 5x the size of the file.",
            True, "auto", 8, False, 40, 15, 4.7),
    Profile("compact", "YouTube Compact", "15% SMALLER", "x264 on the CPU. Slower, about 4x the size.",
            True, "x264", 8, False, 40, 15, 4.0),
    Profile("mini", "YouTube Mini", "SMALLEST", "AV1. Very slow, a bit over 2x the size.",
            True, "av1_small", 8, False, 40, 15, 2.2),
    Profile("local-av1", "Local AV1", "DENSEST", "About 1.5x the size, but slow to make.",
            False, "av1", 2, True, 40, 30, 1.5),
    Profile("local-gpu", "Local GPU", "GPU AV1", "Fast on GPUs with AV1 encoding, else x264.",
            False, "av1_hw", 4, True, 26, 30, 4.0),
    Profile("local-x264", "Local x264", "FULL CONTROL", "Uses your exact settings. Plays anywhere.",
            False, "veryfast", 4, True, 26, 30, 6.5),
)}


@dataclass
class EncodeOptions:
    input: str
    output: str = ""                # empty = next to the input
    profile: str = "youtube"
    width: int = 0                  # 0 = 1280x720 for YouTube, 1920x1080 for local
    height: int = 0
    block: int = 0                  # 0 = the profile's value, also for the next ones
    fps: int = 0
    crf: int = -1
    codec: str = ""
    ecc: bool | None = None         # local only: Hamming(7,4)
    color: bool = False             # local only: 16 colors, 4 bits per block (experimental)
    parity: int = robust.PARITY     # YouTube only: Reed-Solomon bytes per 255
    compress: bool = True
    password: str = ""
    sidecar: bool = True
    ffmpeg: str = ""


@dataclass
class EncodeResult:
    path: str
    header: Header
    frames: int
    size: int
    codec: str
    seconds: float
    warnings: list[str] = field(default_factory=list)


@dataclass
class DecodeOptions:
    input: str
    output_dir: str = ""            # empty = next to the video
    output_name: str = ""           # empty = the original name
    overwrite: bool = False
    gpu: bool = True
    password: str = ""
    ffmpeg: str = ""


@dataclass
class DecodeResult:
    path: str
    size: int
    header: Header
    verified: bool                  # SHA-256 matches the original
    hash_mismatch: bool
    seconds: float
    stats: robust.Stats | None = None


def default_output(input_path: str, profile: str) -> str:
    """Local videos carry LOCAL-ONLY in the name so nobody uploads them by mistake."""
    stem = os.path.splitext(input_path)[0]
    return stem + (".mp4" if PROFILES[profile].youtube else ".LOCAL-ONLY.mp4")


def _sha256(path: str, progress: Progress, stage: str = "Hashing source file") -> bytes:
    sha, total = hashlib.sha256(), os.path.getsize(path)
    with open(path, "rb") as f:
        while chunk := f.read(4 << 20):
            sha.update(chunk)
            progress.report(f.tell(), total, stage)
    return sha.digest()


# ------------------------------------------------------------------ encode --
_broken_encoders: set[str] = set()


def encode_file(o: EncodeOptions, progress: Progress | None = None) -> EncodeResult:
    """Encodes, decodes the video again and compares; raises YTBackupError on failure."""
    progress = progress or Progress()
    started = time.monotonic()
    if not os.path.isfile(o.input):
        raise YTBackupError("The input file does not exist.")
    if o.profile not in PROFILES:
        raise YTBackupError(f"Unknown profile '{o.profile}'.")
    p = PROFILES[o.profile]
    ffmpeg = ff.find_ffmpeg(o.ffmpeg)
    output = os.path.abspath(o.output or default_output(o.input, o.profile))
    if not os.path.splitext(output)[1]:
        output += ".mp4"
    if os.path.normcase(output) == os.path.normcase(os.path.abspath(o.input)):
        raise YTBackupError("The video would overwrite the input file. Choose another name.")
    os.makedirs(os.path.dirname(output), exist_ok=True)

    base = Header(version=VERSION_YOUTUBE if p.youtube else VERSION_CLASSIC, name=os.path.basename(o.input),
                  width=o.width or (1280 if p.youtube else 1920), height=o.height or (720 if p.youtube else 1080),
                  pixel_size=o.block or p.block, fps=o.fps or p.fps, color=o.color and not p.youtube,
                  ecc=not p.youtube and (p.ecc if o.ecc is None else o.ecc))
    if not (1 <= base.pixel_size <= 64 and 1 <= base.fps <= 240 and 32 <= base.width <= 7680 and
            32 <= base.height <= 7680):
        raise YTBackupError("The frame size, block size or frame rate is out of range.")
    if base.color and base.pixel_size % 2:
        raise YTBackupError("16-color mode needs an even block size.")
    if p.youtube:
        base.rs_parity, base.group_frames = o.parity, robust.GROUP_FRAMES
        base.width, base.height, base.pixel_size = robust.snap(base.width, base.height, base.pixel_size)
        robust.Geometry(base.width, base.height, base.pixel_size, o.parity)

    temps: list[str] = []
    part = os.path.splitext(output)[0] + ".part.mp4"
    try:
        base.sha256 = _sha256(o.input, progress)
        payload = _prepare_payload(o, p, base, output, temps, progress)
        if p.youtube:
            _check_length(o, base)
        result, warnings = None, []
        for attempt in _attempts(o, p, base, ffmpeg):
            header, codec, crf = attempt
            progress.log(f"encoding: {header.width}x{header.height}, block {header.pixel_size}, {header.fps} fps, "
                         f"{codec}, crf {crf}")
            try:
                frames = _encode_once(ffmpeg, header, codec, crf, payload, part, progress)
            except (Cancelled, Unsuitable):
                raise
            except YTBackupError as e:
                if codec not in ("h264_nvenc", "h264_qsv", "h264_amf", "av1_hw"):
                    raise
                progress.log(f"{codec} does not work here ({e}); trying the next encoder")
                _broken_encoders.add(codec)
                continue
            progress.log("verifying the encoded video (decode + SHA-256)...")
            if _verify(ffmpeg, part, header, output, o.password, progress):
                progress.log("verification passed")
                result = (header, codec, frames)
                break
            if p.youtube or o.profile == "local-x264":
                break  # these settings are exact: nothing safer to try on its own
            progress.log("verification failed; trying safer settings")
            warnings.append("Safer settings were needed to pass verification.")
        if not result:
            raise YTBackupError("The encoded video failed verification, so it was not kept. " +
                                ("Lower the CRF." if p.youtube else
                                 "Use a bigger block, error correction or a lower CRF."))
        header, codec, frames = result
        os.replace(part, output)
        remove_quietly(sidecar_path(output))
        if o.sidecar:
            header.save_sidecar(output)
    finally:
        remove_quietly(part, *temps)

    if p.youtube and (o.parity < 32 or header.pixel_size < 8):
        warnings.append("These blocks or this error correction are weaker than the tested YouTube settings. "
                        "Try a small upload and download first.")
    elif p.youtube and frames / header.fps > 15 * 60:
        warnings.append("The video is longer than 15 minutes: YouTube only accepts it from a verified account.")
    if not p.youtube:
        warnings.append(LOCAL_WARNING)
    for w in warnings:
        progress.log("WARNING: " + w)
    return EncodeResult(output, header, frames, os.path.getsize(output), codec, time.monotonic() - started, warnings)


def _prepare_payload(o: EncodeOptions, p: Profile, h: Header, output: str, temps: list[str],
                     progress: Progress) -> str:
    """Compression and encryption into temporary files; fills the header."""
    size = os.path.getsize(o.input)
    payload, h.data_bits, h.method = o.input, size * 8, RAW
    stem = os.path.splitext(output)[0]
    if o.compress and size:
        method = LZMS if p.youtube and compress.HAVE_LZMS else DEFLATE
        packed = stem + ".pack.part"
        temps.append(packed)
        packed_size = compress.compress_file(o.input, packed, method, progress)
        if packed_size * 1000 < size * 999:
            payload, h.method = packed, method
            progress.log(f"compression: {fmt_bytes(size)} -> {fmt_bytes(packed_size)}")
        else:
            progress.log("compression: skipped (the data is not compressible)")
    if o.password:
        locked = stem + ".enc.part"
        temps.append(locked)
        crypto.encrypt_file(payload, locked, o.password, h, progress)
        payload = locked
    h.payload_size = os.path.getsize(payload)
    return payload


def _check_length(o: EncodeOptions, h: Header) -> None:
    """A longer video would be encoded for hours and then be rejected."""
    frames = robust.HEADER_FRAMES + robust.Geometry(h.width, h.height, h.pixel_size, o.parity).frames_for(
        h.payload_size)
    hours = frames / h.fps / 3600
    if hours <= robust.MAX_HOURS:
        return
    g = robust.Geometry(*robust.snap(1920, 1080, h.pixel_size), o.parity)
    most = (int(robust.MAX_HOURS * 3600 * h.fps) - robust.HEADER_FRAMES) // g.group * g.group_data
    raise Unsuitable(f"This file needs a {hours:.1f} hour video, and YouTube rejects videos over 12 hours. " +
                     ("Use 1080p instead." if h.height < 1080 and h.payload_size <= most else
                      f"Split it into parts of at most {fmt_bytes(most)} and use 1080p."))


def _attempts(o: EncodeOptions, p: Profile, base: Header, ffmpeg: str):
    """(header, codec, crf) candidates, preferred first."""
    codec = o.codec or p.codec
    crf = p.crf if o.crf < 0 else o.crf
    if p.youtube:
        codecs = [codec]
        if codec in ("auto", "gpu"):
            codecs = [c for c in ("h264_nvenc", "h264_qsv", "h264_amf")
                      if c not in _broken_encoders and ff.has_encoder(ffmpeg, c)] + ["x264"]
        for c in codecs:
            yield replace(base), c, crf
        return
    ladder = [(codec, base.pixel_size, base.ecc, crf)]
    if o.profile == "local-av1":
        ladder.append((codec, 4, True, 26))
    if o.profile != "local-x264":
        ladder.append(("veryfast", 4, True, 26))
    for c, block, ecc, quality in ladder:
        name = {"av1": "libaom-av1", "av1_hw": "av1_nvenc"}.get(c)
        if name and (c in _broken_encoders or not ff.has_encoder(ffmpeg, name, c == "av1_hw")):
            continue
        h = replace(base, pixel_size=block, ecc=ecc)
        h.width, h.height = classic.snap(base.width, base.height, block)
        yield h, c, quality


def _encode_once(ffmpeg: str, h: Header, codec: str, crf: int, payload: str, part: str, progress: Progress) -> int:
    if h.youtube:
        g = robust.Geometry(h.width, h.height, h.pixel_size, h.rs_parity, h.group_frames)
        h.coded_bits = g.frames_for(h.payload_size) * g.cols * g.rows
    else:
        h.coded_bits = classic.payload_frames(h) * classic.bits_per_frame(h)
    writer = ff.VideoWriter(ffmpeg, part, h.width, h.height, h.fps, codec, crf, h.to_comment(),
                            "YTBackup: " + h.name, h.color)
    try:
        with open(payload, "rb") as source:
            frames = (robust if h.youtube else classic).write_frames(h, source, writer.write, progress)
        writer.close()
        return frames
    finally:
        writer.kill()


def _verify(ffmpeg: str, video: str, h: Header, output: str, password: str, progress: Progress) -> bool:
    check = os.path.splitext(output)[0] + ".verify.part"
    try:
        r = _decode(ffmpeg, video, "", password, lambda _h: check, progress.stage("Verifying video"))
        return r.verified and r.header.sha256 == h.sha256
    except Cancelled:
        raise
    except YTBackupError as e:
        progress.log(f"verification: {e}")
        return False
    finally:
        remove_quietly(check)


# ------------------------------------------------------------------ decode --
def decode_video(o: DecodeOptions, progress: Progress | None = None) -> DecodeResult:
    """Restores the hidden file; raises YTBackupError when that is impossible."""
    progress = progress or Progress()
    ffmpeg = ff.find_ffmpeg(o.ffmpeg)
    info = ff.probe(ffmpeg, o.input)
    folder = os.path.abspath(o.output_dir or os.path.dirname(os.path.abspath(o.input)))
    os.makedirs(folder, exist_ok=True)

    def target(h: Header) -> str:
        fallback = os.path.splitext(os.path.basename(o.input))[0] + "_recovered.bin"
        return unique_path(os.path.join(folder, sanitize_file_name(o.output_name or h.name, fallback)), o.overwrite)

    # starting a GPU decoder takes a second or two; short videos are done sooner without
    device = ff.gpu_decoder(ffmpeg, o.input) if o.gpu and info.duration >= 60 else ""
    progress.log(f"video: {info.width}x{info.height}, {info.fps:g} fps, " +
                 (f"GPU decoding ({device})" if device else "software decoding"))
    try:
        result = _decode(ffmpeg, o.input, device, o.password, target, progress, info)
        if not device or result.verified or not result.header.sha256:
            return result
        remove_quietly(result.path)
        problem = "the result did not match"
    except Cancelled:
        raise
    except YTBackupError as e:
        if not device:
            raise
        problem = str(e)
    progress.log(f"GPU decoding: {problem}; trying again in software")
    return _decode(ffmpeg, o.input, "", o.password, target, progress, info)


def _decode(ffmpeg: str, path: str, device: str, password: str, target, progress: Progress,
            info: ff.Probe | None = None) -> DecodeResult:
    started = time.monotonic()
    info = info or ff.probe(ffmpeg, path)
    video = ff.VideoReader(ffmpeg, path, device)
    temps: list[str] = []
    stats = None
    try:
        progress.report(0, 1, "Opening video")
        reader = robust.Reader(info.width, info.height, video.readinto)
        if reader.find_header():
            header = reader.header
        else:
            video.kill()
            header, video = _open_classic(ffmpeg, path, device, info)
        if header.encrypted and not password:
            raise YTBackupError("This video is password protected. Enter its password.")
        progress.log(f"found '{header.name}', {fmt_bytes(header.file_size)}, "
                     f"{'YouTube-safe' if header.youtube else 'classic'} format, block {header.pixel_size}")
        out = target(header)
        part = out + ".part"
        temps.append(part)
        with open(part, "wb") as f:
            if header.youtube:
                stats = reader.read_payload(f.write, progress)
            else:
                got = classic.read_payload(header, video.readinto, f.write, progress)
        if stats and stats.failed:
            raise YTBackupError(
                f"The video is too damaged: {stats.failed} of {stats.codewords} data blocks could not be repaired "
                f"({stats.frames_missing} frames missing). Download it again at the original resolution.")
        if stats is None and got < header.payload_size:
            raise YTBackupError(f"The video is incomplete: {got} of {header.payload_size} bytes were found.")
        if stats:
            progress.log(f"repaired {stats.corrected} bytes ({stats.damage:.3%}), "
                         f"{stats.frames_missing} frames missing, at most {stats.worst} per 255-byte codeword")
        if header.encrypted:
            temps.append(out + ".dec.part")
            crypto.decrypt_file(part, temps[-1], password, header, progress)
            part = temps[-1]
        if header.method != RAW:
            temps.append(out + ".raw.part")
            digest = compress.decompress_file(part, temps[-1], header.method, progress)
            part = temps[-1]
        else:
            digest = _sha256(part, progress, "Checking the file")
        size = os.path.getsize(part)
        if header.data_bits and size != header.file_size:
            raise YTBackupError(f"The recovered size is wrong ({size} instead of {header.file_size} bytes).")
        os.replace(part, out)
        verified = bool(header.sha256) and digest == header.sha256
        progress.report(1, 1, "Done")
        return DecodeResult(out, size, header, verified, bool(header.sha256) and not verified,
                            time.monotonic() - started, stats)
    finally:
        video.kill()
        remove_quietly(*temps)


def _find_classic_header(ffmpeg: str, path: str, info: ff.Probe) -> tuple[Header | None, str]:
    stored = Header.from_comment(info.comment)
    if stored and not stored.youtube and not (stored.width % stored.pixel_size or stored.height % stored.pixel_size):
        return stored, "MP4 comment"
    reader = ff.VideoReader(ffmpeg, path)
    try:
        frames = np.zeros((classic.header_frames(info.width, info.height), info.height, info.width), np.uint8)
        if reader.readinto(frames) == frames.nbytes:
            found = classic.read_header(frames, info.width, info.height)
            if found:
                return found, "video header"
    finally:
        reader.kill()
    return Header.load_sidecar(path), "sidecar file"


def _open_classic(ffmpeg: str, path: str, device: str, info: ff.Probe) -> tuple[Header, ff.VideoReader]:
    header, _source = _find_classic_header(ffmpeg, path, info)
    if not header:
        raise YTBackupError(
            "No YTBackup data was found in this video. If it was made with an older version or a local profile and "
            "then went through YouTube, YouTube destroyed the data: encode the original file again with a YouTube "
            "profile.")
    same = (header.width, header.height) == (info.width, info.height)
    video = ff.VideoReader(ffmpeg, path, device, header.color, None if same else (header.width, header.height))
    if header.in_pixels:
        skip = np.zeros(classic.header_frames(header.width, header.height) * classic.frame_size(header), np.uint8)
        video.readinto(skip)
    return header, video


# ----------------------------------------------------------------- inspect --
@dataclass
class VideoInfo:
    width: int
    height: int
    fps: float
    duration: float
    header: Header | None
    source: str


def inspect_video(path: str, ffmpeg: str = "") -> VideoInfo:
    ffmpeg = ff.find_ffmpeg(ffmpeg)
    info = ff.probe(ffmpeg, path)
    video = ff.VideoReader(ffmpeg, path)
    try:
        reader = robust.Reader(info.width, info.height, video.readinto)
        header, source = (reader.header, "video header") if reader.find_header() else (None, "")
    finally:
        video.kill()
    if not header:
        header, source = _find_classic_header(ffmpeg, path, info)
    return VideoInfo(info.width, info.height, info.fps, info.duration, header, source if header else "")
