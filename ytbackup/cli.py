"""Command line: python -m ytbackup encode|decode|inspect|gui"""

from __future__ import annotations

import argparse
import getpass
import sys

from . import __version__
from .common import Cancelled, Progress, YTBackupError, fmt_bytes, fmt_duration
from .engine import PROFILES, DecodeOptions, EncodeOptions, decode_video, encode_file, inspect_video

EXIT_OK, EXIT_ERROR, EXIT_MISMATCH, EXIT_CANCELLED = 0, 1, 2, 3


def _console(quiet: bool) -> Progress:
    if quiet:
        return Progress()
    last = [None]

    def on_progress(done: int, total: int, stage: str) -> None:
        now = (stage, done * 100 // total if total else 0)
        if now != last[0]:
            last[0] = now
            print(f"\r  {stage:<24} {now[1]:3d}%", end="\n" if now[1] >= 100 else "", flush=True)

    return Progress(on_progress, lambda line: print(f"\r  {line}", flush=True))


def _password(value: str | None) -> str:
    return getpass.getpass("Password: ") if value == "-" else value or ""


def _parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(prog="ytbackup", description="Keep any file inside a video that survives YouTube.")
    top.add_argument("--version", action="version", version=__version__)
    sub = top.add_subparsers(dest="command", required=True)

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--ffmpeg", default="", help="ffmpeg to use (found automatically otherwise)")
    common.add_argument("--quiet", action="store_true", help="print only the final summary")
    password = argparse.ArgumentParser(add_help=False)
    password.add_argument("--password", metavar="TEXT", help="AES-256 password; '-' asks for it without showing it")

    e = sub.add_parser("encode", parents=[common, password], help="turn a file into a video",
                       formatter_class=argparse.RawDescriptionHelpFormatter,
                       epilog="profiles:\n" + "\n".join(f"  {p.key:<12}{p.description}" for p in PROFILES.values()))
    e.add_argument("input")
    e.add_argument("output", nargs="?", default="", help="default: next to the input")
    e.add_argument("--profile", choices=PROFILES, default="youtube")
    e.add_argument("--size", default="", metavar="WxH", help="default 1280x720 (YouTube) or 1920x1080 (local)")
    e.add_argument("--1080p", dest="hd", action="store_true", help="short for --size 1920x1080")
    e.add_argument("--block", type=int, default=0, help="block size in pixels")
    e.add_argument("--fps", type=int, default=0)
    e.add_argument("--crf", type=int, default=-1, help="quality; higher = smaller video")
    e.add_argument("--codec", default="", help="auto, x264, av1_small, h264_nvenc, h264_qsv, h264_amf, av1, "
                                               "av1_hw or an x264 speed preset")
    e.add_argument("--parity", type=int, default=64, help="YouTube profiles: Reed-Solomon bytes per 255")
    e.add_argument("--no-ecc", action="store_true", help="local profiles: no Hamming error correction")
    e.add_argument("--color", action="store_true", help="local profiles: 16 colors, 4 bits per block (experimental)")
    e.add_argument("--no-compress", action="store_true")
    e.add_argument("--no-sidecar", action="store_true", help="do not write <video>.meta.json")

    d = sub.add_parser("decode", parents=[common, password], help="get the file back")
    d.add_argument("input")
    d.add_argument("--out-dir", default="", help="default: next to the video")
    d.add_argument("--name", default="", help="use this file name instead of the original one")
    d.add_argument("--overwrite", action="store_true")
    d.add_argument("--no-gpu", action="store_true", help="decode the video in software only")

    i = sub.add_parser("inspect", parents=[common], help="show what a video contains")
    i.add_argument("input")
    sub.add_parser("gui", help="open the window (also the default without arguments)")
    return top


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if not argv or argv[0] == "gui":
        from .gui import main as gui_main
        return gui_main(argv[1] if len(argv) > 1 else "")
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")  # file names the console cannot show
    a = _parser().parse_args(argv)
    try:
        return {"encode": _encode, "decode": _decode, "inspect": _inspect}[a.command](a)
    except (KeyboardInterrupt, Cancelled):
        print("\nCancelled.")
        return EXIT_CANCELLED
    except (YTBackupError, OSError) as e:
        print(f"\nError: {e}", file=sys.stderr)
        return EXIT_ERROR


def _encode(a: argparse.Namespace) -> int:
    width = height = 0
    if a.hd:
        width, height = 1920, 1080
    elif a.size:
        try:
            width, height = (int(v) for v in a.size.lower().split("x"))
        except ValueError:
            raise YTBackupError("--size must look like 1920x1080.") from None
    r = encode_file(EncodeOptions(a.input, a.output, a.profile, width, height, a.block, a.fps, a.crf, a.codec,
                                  False if a.no_ecc else None, a.color, a.parity, not a.no_compress,
                                  _password(a.password), not a.no_sidecar, a.ffmpeg), _console(a.quiet))
    print(f"\nVerified: {r.path}\n  {fmt_bytes(r.size)}, {r.frames} frames, "
          f"{fmt_duration(r.frames / r.header.fps)} of video, made in {fmt_duration(r.seconds)}")
    if a.quiet:
        for w in r.warnings:
            print("  WARNING: " + w)
    return EXIT_OK


def _decode(a: argparse.Namespace) -> int:
    r = decode_video(DecodeOptions(a.input, a.out_dir, a.name, a.overwrite, not a.no_gpu, _password(a.password),
                                   a.ffmpeg), _console(a.quiet))
    state = ("SHA-256 matches the original" if r.verified else
             "SHA-256 DOES NOT MATCH: the file is damaged" if r.hash_mismatch else
             "not verified (the video holds no SHA-256)")
    print(f"\nRecovered: {r.path}\n  {fmt_bytes(r.size)} in {fmt_duration(r.seconds)}, {state}")
    return EXIT_MISMATCH if r.hash_mismatch else EXIT_OK


def _inspect(a: argparse.Namespace) -> int:
    v = inspect_video(a.input, a.ffmpeg)
    print(f"Video:       {v.width}x{v.height}, {v.fps:g} fps, {fmt_duration(v.duration)}")
    h = v.header
    if not h:
        print("Contents:    no YTBackup data found")
        return EXIT_ERROR
    rows = [("File", h.name), ("Size", f"{fmt_bytes(h.file_size)} ({h.file_size} bytes)"),
            ("Format", "YouTube-safe" if h.youtube else "classic (local only)"),
            ("Blocks", f"{h.pixel_size} px" + (", 16 colors" if h.color else "")),
            ("Correction", f"Reed-Solomon, {h.rs_parity} of 255 bytes" if h.youtube else
             "Hamming(7,4)" if h.ecc else "none"),
            ("Compression", {0: "none", 1: "DEFLATE", 2: "LZMS"}[h.method]),
            ("Password", "yes" if h.encrypted else "no"),
            ("SHA-256", h.sha256.hex() or "not stored"), ("Found in", v.source)]
    for name, value in rows:
        print(f"{name + ':':<13}{value}")
    return EXIT_OK
