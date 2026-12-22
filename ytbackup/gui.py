"""Dark desktop window (CustomTkinter)."""

from __future__ import annotations

import ctypes
import json
import math
import os
import queue
import subprocess
import sys
import threading
import time
from tkinter import filedialog

import customtkinter as ctk
from PIL import Image, ImageDraw

from . import __version__, robust
from .common import Cancelled, Progress, YTBackupError, fmt_bytes, fmt_duration
from .engine import (PROFILES, DecodeOptions, EncodeOptions, decode_video, default_output, encode_file, inspect_video)
from .ffmpeg import find_ffmpeg

BG, SIDEBAR, CARD, TILE, FIELD = "#0b0e15", "#0c0f16", "#161b24", "#1a202b", "#1f2632"
LINE, LINE_HI = "#252c39", "#3a455a"
TEXT, TEXT2, TEXT3 = "#e8ecf4", "#97a1b4", "#6a758a"
ACCENT, ACCENT_HI, ACCENT_DK, ACCENT_BG, VIOLET = "#4f6bff", "#7088ff", "#4058da", "#1e2547", "#966eff"
GREEN, GREEN_BG, AMBER, AMBER_BG, RED, RED_BG = "#2ed59a", "#14342e", "#f5b52e", "#382d16", "#f45c62", "#3c1c22"

ASSETS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets")
WINDOWS = sys.platform == "win32"
FAMILY = "Segoe UI" if WINDOWS else "Helvetica"
SEMIBOLD = "Segoe UI Semibold" if WINDOWS else "Helvetica"

STAGES = {
    "Hashing": ("Reading the file", "Taking a fingerprint (SHA-256) of the original."),
    "Compressing": ("Compressing", "Making the file smaller first, without losing anything."),
    "Encrypting": ("Encrypting", "Locking the data with your password."),
    "Encoding": ("Writing the video", "Turning the data into blocks and encoding them."),
    "Verifying": ("Verifying", "Decoding the new video again and comparing it with the original."),
    "Opening": ("Opening the video", "Looking for the YTBackup header."),
    "Reading": ("Reading the video", "Reading every block and repairing the damage."),
    "Decrypting": ("Decrypting", "Unlocking the data with your password."),
    "Decompressing": ("Unpacking", "Restoring the original file."),
    "Checking": ("Checking", "Comparing the SHA-256 with the original."),
}
RESOLUTIONS = {"1080p": (1920, 1080), "720p": (1280, 720), "480p": (854, 480), "360p": (640, 360)}


def font(size: int = 13, strong: bool = False) -> ctk.CTkFont:
    return ctk.CTkFont(SEMIBOLD if strong else FAMILY, size, "normal" if WINDOWS or not strong else "bold")


def settings_path() -> str:
    base = os.environ.get("APPDATA") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, "YTBackup", "python-settings.json")


def _rgb(color: str) -> tuple[int, int, int]:
    return tuple(int(color[i:i + 2], 16) for i in (1, 3, 5))


def wrap_to_width(label: ctk.CTkLabel) -> ctk.CTkLabel:
    """Wraps the text at the width the layout gives the label."""
    pending = []

    def fit() -> None:
        pending.clear()
        width = max(100, math.ceil(label.winfo_width() / label._get_widget_scaling()))
        if width != label.cget("wraplength"):
            label.configure(wraplength=width)

    def resized(_event) -> None:  # wait for the final layout: wrapping changes sizes again
        if not pending:
            pending.append(label.after(30, fit))
    label.bind("<Configure>", resized)
    return label


# ----------------------------------------------------------------- widgets --
class Ring(ctk.CTkFrame):
    """Round progress bar with a gradient, or a result mark."""

    SIZE, WIDTH, ZOOM = 176, 12, 3

    def __init__(self, master) -> None:
        super().__init__(master, fg_color="transparent", width=self.SIZE, height=self.SIZE)
        self._picture = ctk.CTkLabel(self, text="")
        self._picture.place(x=0, y=0)
        self._big = ctk.CTkLabel(self, text="", font=font(30, True), text_color=TEXT, fg_color=CARD, height=36)
        self._small = ctk.CTkLabel(self, text="", font=font(12), text_color=TEXT2, fg_color=CARD, height=18)
        self._last = None

    def show(self, fraction: float | None, big: str, small: str, color: str = ACCENT, end: str = VIOLET,
             mark: str = "", spin: float = 0.0) -> None:
        state = (None if fraction is None else round(fraction, 3), big, small, color, mark, round(spin, 2))
        if state == self._last:
            return
        self._last = state
        z = self.ZOOM
        size, inset = self.SIZE * z, self.WIDTH * z // 2 + z
        img = Image.new("RGB", (size, size), CARD)
        d = ImageDraw.Draw(img)
        c, r, w = size / 2, size / 2 - inset, self.WIDTH * z
        d.ellipse([inset - w / 2, inset - w / 2, size - inset + w / 2, size - inset + w / 2], outline=LINE, width=w)
        start, sweep = (spin * 360, 80.0) if fraction is None else (0.0, 360 * fraction)
        a, b = _rgb(color), _rgb(end)
        steps = int(sweep * 1.5)
        for i in range(steps + 1 if sweep > 0 else 0):  # round dots form a smooth gradient arc
            t = i / max(1, steps)
            angle = math.radians(start + sweep * t - 90)
            x, y = c + r * math.cos(angle), c + r * math.sin(angle)
            d.ellipse([x - w / 2, y - w / 2, x + w / 2, y + w / 2],
                      fill=tuple(round(p + (q - p) * t) for p, q in zip(a, b)))
        if mark:
            lines = {"check": [[(-26, 2), (-8, 20), (28, -18)]], "cross": [[(-20, -20), (20, 20)], [(20, -20), (-20, 20)]],
                     "stop": [[(-18, -18), (18, -18), (18, 18), (-18, 18), (-18, -18)]]}[mark]
            for line in lines:
                points = [(c + x * z, c + y * z) for x, y in line]
                d.line(points, fill=color, width=7 * z, joint="curve")
                for x, y in points:
                    d.ellipse([x - 3.5 * z, y - 3.5 * z, x + 3.5 * z, y + 3.5 * z], fill=color)
        self._picture.configure(image=ctk.CTkImage(img, size=(self.SIZE, self.SIZE)))
        for label, text, rel in ((self._big, big, 0.44), (self._small, small, 0.62)):
            if text and not mark:
                label.configure(text=text)
                label.place(relx=0.5, rely=rel, anchor="center")
            else:
                label.place_forget()


class Tile(ctk.CTkFrame):
    """One selectable profile."""

    def __init__(self, master, profile, on_pick) -> None:
        super().__init__(master, fg_color=TILE, border_color=LINE, border_width=1, corner_radius=12)
        self.key = profile.key
        self.grid_columnconfigure(0, weight=1)
        self._dot = ctk.CTkLabel(self, text="", width=16, height=16)
        self._dot.grid(row=0, column=1, padx=(0, 12), pady=(12, 0), sticky="ne")
        name = ctk.CTkLabel(self, text=profile.title, font=font(14, True), text_color=TEXT, height=20, anchor="w")
        name.grid(row=0, column=0, padx=(14, 4), pady=(11, 0), sticky="ew")
        self._tag = ctk.CTkLabel(self, text=profile.tag, font=font(11), text_color=TEXT3, height=16, anchor="w")
        self._tag.grid(row=1, column=0, columnspan=2, padx=14, sticky="ew")
        text = ctk.CTkLabel(self, text=profile.description, font=font(12), text_color=TEXT2, anchor="nw",
                            justify="left", wraplength=160, height=36)
        wrap_to_width(text)
        text.grid(row=2, column=0, columnspan=2, padx=14, pady=(8, 12), sticky="ew")
        for w in (self, self._dot, name, self._tag, text):
            w.bind("<Button-1>", lambda _e: on_pick(self.key))
            w.configure(cursor="hand2")
        self.select(False)

    def select(self, on: bool) -> None:
        self.configure(fg_color=ACCENT_BG if on else TILE, border_color=ACCENT if on else LINE,
                       border_width=2 if on else 1)
        self._tag.configure(text_color=ACCENT_HI if on else TEXT3)
        img = Image.new("RGBA", (64, 64))
        d = ImageDraw.Draw(img)
        if on:
            d.ellipse([2, 2, 62, 62], fill=ACCENT)
            d.line([(18, 33), (28, 43), (46, 23)], fill="white", width=7, joint="curve")
        else:
            d.ellipse([4, 4, 60, 60], outline=LINE_HI, width=6)
        self._dot.configure(image=ctk.CTkImage(img, size=(16, 16)))


def logo() -> Image.Image:
    img = Image.new("RGBA", (240, 240))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([0, 0, 239, 239], 60, fill=ACCENT)
    for points in (((0.22, -1.0), (-0.62, 0.16), (0.10, 0.16)), ((-0.22, 1.0), (0.62, -0.16), (-0.10, -0.16))):
        d.polygon([(120 + 76 * a, 120 + 76 * b) for a, b in points], fill="white")
    return img


def card(master, title: str = "", subtitle: str = "") -> ctk.CTkFrame:
    frame = ctk.CTkFrame(master, fg_color=CARD, border_color=LINE, border_width=1, corner_radius=14)
    frame.pack(fill="x", pady=(0, 16))
    body = ctk.CTkFrame(frame, fg_color="transparent")
    body.pack(fill="both", expand=True, padx=22, pady=18)
    if title:
        note(body, title, TEXT, 15, True)
    if subtitle:
        note(body, subtitle, TEXT2).pack_configure(pady=(0, 12))
    return body


def note(master, text: str, color: str = TEXT3, size: int = 12, strong: bool = False) -> ctk.CTkLabel:
    label = ctk.CTkLabel(master, text=text, font=font(size, strong), text_color=color, anchor="w", justify="left",
                         height=20)
    label.pack(fill="x")

    return wrap_to_width(label)


def entry(master, variable, **options) -> ctk.CTkEntry:
    return ctk.CTkEntry(master, textvariable=variable, fg_color=FIELD, border_color=LINE, text_color=TEXT, height=38,
                        corner_radius=10, font=font(13), **options)


def button(master, text: str, command, primary: bool = False, **options) -> ctk.CTkButton:
    look = ({"fg_color": ACCENT, "hover_color": ACCENT_HI, "text_color": "white"} if primary else
            {"fg_color": TILE, "hover_color": FIELD, "text_color": TEXT, "border_color": LINE_HI, "border_width": 1})
    return ctk.CTkButton(master, text=text, command=command, font=font(13, primary), corner_radius=10,
                         height=options.pop("height", 38), **look, **options)


def toggle(master, title: str, hint: str, variable) -> None:
    row = ctk.CTkFrame(master, fg_color="transparent")
    row.pack(fill="x", pady=(0, 10))
    ctk.CTkSwitch(row, text="", variable=variable, width=44, progress_color=ACCENT, fg_color=LINE_HI,
                  button_color=TEXT, button_hover_color="white").pack(side="right")
    note(row, title, TEXT, 13)
    note(row, hint)


def segments(master, values, variable, command=None) -> ctk.CTkSegmentedButton:
    s = ctk.CTkSegmentedButton(master, values=values, variable=variable, command=command, font=font(13), height=34,
                               fg_color=FIELD, selected_color=ACCENT, selected_hover_color=ACCENT_HI,
                               unselected_color=FIELD, unselected_hover_color=LINE_HI, text_color=TEXT,
                               corner_radius=10)
    s.pack(anchor="w", pady=(4, 6))
    return s


# ------------------------------------------------------------------ window --
class App(ctk.CTk):
    def __init__(self, open_file: str = "") -> None:
        ctk.set_appearance_mode("dark")
        super().__init__(fg_color=BG)
        self.title("YTBackup")
        scale = self._get_window_scaling()
        x, y, right, bottom = self._work_area()
        width = min(1220, int((right - x) / scale) - 20)
        height = min(790, int((bottom - y) / scale) - 45)  # room for the title bar
        self.geometry(f"{width}x{height}+{x + (right - x - int(width * scale)) // 2}+{y + 5}")
        self.minsize(min(1040, width), min(600, height))
        if WINDOWS:
            self.after(250, lambda: self.iconbitmap(os.path.join(ASSETS, "app.ico")))
        self._events: queue.Queue = queue.Queue()
        self._job: Progress | None = None
        self._thread: threading.Thread | None = None
        self._closing = False
        self._page = "Encode"
        self._result_path = ""
        self._summary = ""
        self._outcome = "idle"      # idle, run, done, failed, cancelled
        self._stage, self._done, self._total = "", 0, 0
        self._job_start = self._stage_start = 0.0
        self._shown = 0.0
        self._variables()
        self._load_settings()
        self._build()
        self._pick_profile(self.profile.get())
        self._show_page("Encode")
        self.bind_all("<Control-o>", lambda _e: self._browse_input())
        self.bind_all("<Control-Return>", lambda _e: self._start())
        self.bind_all("<Escape>", lambda _e: self._cancel())
        self.protocol("WM_DELETE_WINDOW", self._close)
        if open_file:
            if open_file.lower().endswith((".mp4", ".webm", ".mkv")):
                self._show_page("Decode")
            self._open(open_file)
        self.after(50, self._tick)

    def _work_area(self) -> tuple[int, int, int, int]:
        """The screen without the taskbar. Tk itself reports unscaled numbers on Windows."""
        if WINDOWS:
            area = (ctypes.c_long * 4)()
            if ctypes.windll.user32.SystemParametersInfoW(0x30, 0, area, 0):  # SPI_GETWORKAREA
                return tuple(area)
        return 0, 0, self.winfo_screenwidth(), self.winfo_screenheight() - 60

    def _variables(self) -> None:
        self.src, self.out, self.enc_password = ctk.StringVar(), ctk.StringVar(), ctk.StringVar()
        self.video, self.out_dir, self.dec_password = ctk.StringVar(), ctk.StringVar(), ctk.StringVar()
        self.profile = ctk.StringVar(value="youtube")
        self.yt_res, self.local_res = ctk.StringVar(value="720p"), ctk.StringVar(value="1080p")
        self.block, self.local_fps, self.crf = (ctk.StringVar(value=v) for v in ("4", "30", "26"))
        self.ecc, self.compress = ctk.BooleanVar(value=True), ctk.BooleanVar(value=True)
        self.overwrite, self.gpu = ctk.BooleanVar(value=False), ctk.BooleanVar(value=True)
        self.sidecar = ctk.BooleanVar(value=True)
        self.ffmpeg = ctk.StringVar()
        self._saved = {"profile": self.profile, "yt_res": self.yt_res, "local_res": self.local_res,
                       "block": self.block, "fps": self.local_fps, "crf": self.crf, "ecc": self.ecc,
                       "compress": self.compress, "overwrite": self.overwrite, "gpu": self.gpu,
                       "sidecar": self.sidecar, "ffmpeg": self.ffmpeg}

    def _load_settings(self) -> None:
        try:
            with open(settings_path(), encoding="utf-8") as f:
                stored = json.load(f)
            for name, var in self._saved.items():
                if type(stored.get(name)) is type(var.get()):
                    var.set(stored[name])
        except (OSError, ValueError, AttributeError):
            pass
        if self.profile.get() not in PROFILES:
            self.profile.set("youtube")

    def _save_settings(self) -> None:
        """Passwords and file names are never saved."""
        try:
            os.makedirs(os.path.dirname(settings_path()), exist_ok=True)
            with open(settings_path(), "w", encoding="utf-8") as f:
                json.dump({name: var.get() for name, var in self._saved.items()}, f, indent=1)
        except OSError:
            pass

    # -------------------------------------------------------------- layout --
    def _build(self) -> None:
        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(1, weight=1)
        side = ctk.CTkFrame(self, fg_color=SIDEBAR, corner_radius=0, width=210)
        side.grid(row=0, column=0, rowspan=3, sticky="ns")
        side.pack_propagate(False)
        head = ctk.CTkFrame(side, fg_color="transparent")
        head.pack(fill="x", padx=18, pady=(20, 26))
        ctk.CTkLabel(head, text="", image=ctk.CTkImage(logo(), size=(40, 40))).pack(side="left", padx=(0, 12))
        note(head, "YTBackup", TEXT, 15, True)
        note(head, "file to video", TEXT2)
        self._nav = {}
        for name in ("Encode", "Decode", "Settings"):
            b = ctk.CTkButton(side, text=name, anchor="w", height=42, corner_radius=10, font=font(14),
                              fg_color="transparent", hover_color=TILE, text_color=TEXT2,
                              command=lambda n=name: self._show_page(n))
            b.pack(fill="x", padx=12, pady=3)
            self._nav[name] = b
        foot = ctk.CTkFrame(side, fg_color="transparent")
        foot.pack(side="bottom", fill="x", padx=18, pady=16)
        self._engine_label = note(foot, "")
        note(foot, f"v{__version__}  -  Python edition")
        self._check_engine()
        self.ffmpeg.trace_add("write", lambda *_: self._check_engine())

        top = ctk.CTkFrame(self, fg_color="transparent")
        top.grid(row=0, column=1, columnspan=2, sticky="ew", padx=28, pady=(18, 12))
        self._title = note(top, "", TEXT, 21, True)
        self._title.configure(height=30)
        self._subtitle = note(top, "", TEXT2)

        self._pages = {}
        for name, build in (("Encode", self._build_encode), ("Decode", self._build_decode),
                            ("Settings", self._build_settings)):
            page = ctk.CTkScrollableFrame(self, fg_color="transparent", scrollbar_button_color=LINE,
                                          scrollbar_button_hover_color=LINE_HI)
            page.grid(row=1, column=1, sticky="nsew", padx=(22, 4))
            # CTkScrollbar redraws the whole window from inside its own update,
            # which recurses without end while the page is being laid out
            page._scrollbar._canvas.update_idletasks = lambda: None
            build(page)
            self._pages[name] = page

        right = ctk.CTkFrame(self, fg_color="transparent", width=320)
        right.grid(row=1, column=2, sticky="ns", padx=(4, 26))
        right.pack_propagate(False)
        self._build_status(right)

        bar = ctk.CTkFrame(self, fg_color=SIDEBAR, corner_radius=0, height=76)
        bar.grid(row=2, column=1, columnspan=2, sticky="ew")
        bar.grid_columnconfigure(0, weight=1)
        self._hint = ctk.CTkLabel(bar, text="", font=font(12), text_color=TEXT3, anchor="w", justify="left")
        self._hint.grid(row=0, column=0, sticky="ew", padx=28, pady=16)
        self._go = button(bar, "Encode video", self._start, True, width=210, height=44)
        self._go.grid(row=0, column=1, padx=26, pady=14)

    def _file_row(self, body, label: str, variable, text: str, command) -> None:
        note(body, label, TEXT2)
        row = ctk.CTkFrame(body, fg_color="transparent")
        row.pack(fill="x", pady=(2, 12))
        button(row, text, command, width=100).pack(side="right", padx=(10, 0))
        entry(row, variable).pack(side="left", fill="x", expand=True)

    def _build_encode(self, page) -> None:
        body = card(page, "Source & destination", "The file is packed into the video frames - any type")
        self._file_row(body, "File to hide", self.src, "Open", self._browse_input)
        self._file_row(body, "Output video (.mp4)", self.out, "Save as", self._browse_output)
        self._src_info = note(body, "")
        self.src.trace_add("write", lambda *_: self._refresh())
        self.out.trace_add("write", lambda *_: self._refresh())

        body = card(page, "Encoding profile", "Every video is decoded again and compared before it counts as done")
        self._tiles = []
        for youtube, color, text in ((True, GREEN, "For YouTube - survives the upload and download"),
                                     (False, AMBER, "Local only - for disks and cloud drives; YouTube destroys these")):
            note(body, text, color)
            row = ctk.CTkFrame(body, fg_color="transparent")
            row.pack(fill="x", pady=(4, 12))
            for i, p in enumerate(p for p in PROFILES.values() if p.youtube == youtube):
                row.grid_columnconfigure(i, weight=1, uniform="tile")
                tile = Tile(row, p, self._pick_profile)
                tile.grid(row=0, column=i, sticky="nsew", padx=(0 if i == 0 else 10, 0))
                self._tiles.append(tile)

        self._yt_box = ctk.CTkFrame(body, fg_color="transparent")
        note(self._yt_box, "Resolution", TEXT2)
        segments(self._yt_box, ["720p", "1080p"], self.yt_res, lambda _v: self._refresh())
        self._yt_note = note(self._yt_box, "")
        self._estimate = note(self._yt_box, "", TEXT2)

        self._local_box = ctk.CTkFrame(body, fg_color="transparent")
        note(self._local_box, "Do not upload this video to YouTube: the file inside it would be lost. "
                              "Pick a profile from the first row for YouTube.", AMBER).pack_configure(pady=(0, 8))
        note(self._local_box, "Resolution", TEXT2)
        segments(self._local_box, list(RESOLUTIONS), self.local_res)
        self._exact_box = ctk.CTkFrame(self._local_box, fg_color="transparent")
        row = ctk.CTkFrame(self._exact_box, fg_color="transparent")
        row.pack(fill="x", pady=(4, 10))
        for text, var in (("Block size (px)", self.block), ("Frames per second", self.local_fps),
                          ("CRF (higher = smaller)", self.crf)):
            cell = ctk.CTkFrame(row, fg_color="transparent")
            cell.pack(side="left", padx=(0, 14))
            note(cell, text, TEXT2)
            entry(cell, var, width=140).pack()
        toggle(self._exact_box, "Error correction", "Hamming(7,4): repairs single wrong blocks", self.ecc)

        body = card(page, "Compression & encryption", "Applied to the file before it becomes a video")
        toggle(body, "Compress first", "Lossless; used only when it makes the file smaller", self.compress)
        note(body, "Password (AES-256, optional)", TEXT2)
        entry(body, self.enc_password, show="\u2022").pack(fill="x", pady=(2, 4))
        note(body, "Without this password the file cannot be recovered. It is never saved.")

    def _build_decode(self, page) -> None:
        body = card(page, "Video & destination", "Settings are read from the video itself")
        self._file_row(body, "Video to decode", self.video, "Open", self._browse_input)
        self._file_row(body, "Folder for the recovered file", self.out_dir, "Choose", self._browse_folder)
        row = ctk.CTkFrame(body, fg_color="transparent")
        row.pack(fill="x")
        button(row, "What is inside?", self._inspect, width=130).pack(side="left", padx=(0, 14))
        self._contents = ctk.CTkLabel(row, text="", font=font(12), text_color=TEXT2, anchor="w", justify="left",
                                      wraplength=440)
        self._contents.pack(side="left", fill="x", expand=True)
        self.video.trace_add("write", lambda *_: self._contents.configure(text=""))
        body = card(page, "Options", "Damage is repaired and the result is checked against its SHA-256")
        toggle(body, "Overwrite an existing file", "Otherwise the recovered file gets a numbered name", self.overwrite)
        note(body, "Password (only for encrypted videos)", TEXT2)
        entry(body, self.dec_password, show="\u2022").pack(fill="x", pady=(2, 4))
        note(body, "A wrong password fails cleanly and writes nothing.")

    def _build_settings(self, page) -> None:
        body = card(page, "Video engine", "ffmpeg comes with the Python packages; another one can be used instead")
        self._file_row(body, "ffmpeg (empty = automatic)", self.ffmpeg, "Locate", self._browse_ffmpeg)
        toggle(body, "GPU video decoding", "Used for longer videos; switches to software when the GPU fails", self.gpu)
        toggle(body, "Write the .meta.json file", "A readable copy of the settings next to the video; "
                                                  "not needed to get the file back", self.sidecar)
        body = card(page, "About", f"YTBackup {__version__}, Python edition")
        note(body, "Files are stored as black and white blocks inside a normal MP4. YouTube profiles use large blocks "
                   "and Reed-Solomon error correction, so the file can be rebuilt after YouTube has re-encoded the "
                   "video. Videos can be exchanged with the C++ edition in both directions.", TEXT2)

    def _build_status(self, right) -> None:
        body = card(right)
        row = ctk.CTkFrame(body, fg_color="transparent")
        row.pack(fill="x", pady=(0, 14))
        self._chip = ctk.CTkLabel(row, text="Idle", font=font(12), corner_radius=12, height=24, width=70)
        self._chip.pack(side="right")
        ctk.CTkLabel(row, text="Run status", font=font(14, True), text_color=TEXT).pack(side="left")
        self._ring = Ring(body)
        self._ring.pack()
        self._headline = ctk.CTkLabel(body, text="", font=font(14, True), text_color=TEXT)
        self._headline.pack(pady=(12, 4))
        self._detail = note(body, "", TEXT2)
        self._stats = ctk.CTkLabel(body, text="", font=font(12), text_color=TEXT3, justify="left", anchor="w")
        self._stats.pack(fill="x", pady=(6, 0))
        self._actions = ctk.CTkFrame(body, fg_color="transparent")
        button(self._actions, "Show file", self._reveal, width=122, height=34).pack(side="left")
        button(self._actions, "Copy info", self._copy, width=122, height=34).pack(side="right")
        body = card(right, "Activity")
        self._log = ctk.CTkTextbox(body, fg_color="#0e1219", text_color=TEXT2, height=170, corner_radius=8,
                                   font=ctk.CTkFont("Consolas" if WINDOWS else "Menlo", 11), wrap="word",
                                   state="disabled")
        self._log.pack(fill="both", expand=True)
        self._log._y_scrollbar._canvas.update_idletasks = lambda: None

    # -------------------------------------------------------------- content --
    def _show_page(self, name: str) -> None:
        self._page = name
        for n, page in self._pages.items():
            page.grid() if n == name else page.grid_remove()
            self._nav[n].configure(fg_color=ACCENT_BG if n == name else "transparent",
                                   text_color=TEXT if n == name else TEXT2)
        title, subtitle = {
            "Encode": ("Encode a file", "Hide any file inside an MP4 that still plays - recover it byte for byte."),
            "Decode": ("Decode a video", "Get the hidden file back, also after a trip through YouTube."),
            "Settings": ("Settings", "Saved automatically.")}[name]
        self._title.configure(text=title)
        self._subtitle.configure(text=subtitle)
        self._draw_status()

    def _pick_profile(self, key: str) -> None:
        if self._running:
            return
        old = self.profile.get()
        self.profile.set(key)
        for tile in self._tiles:
            tile.select(tile.key == key)
        p = PROFILES[key]
        (self._local_box if p.youtube else self._yt_box).pack_forget()
        (self._yt_box if p.youtube else self._local_box).pack(fill="x")
        if key == "local-x264":
            self._exact_box.pack(fill="x")
        else:
            self._exact_box.pack_forget()
        # a name that was suggested follows the profile; a name the user typed stays
        if self.src.get() and self.out.get() == default_output(self.src.get(), old):
            self.out.set(default_output(self.src.get(), key))
        self._refresh()

    def _open(self, path: str) -> None:
        """A new input file for the current page."""
        path = os.path.abspath(path)
        if self._page == "Decode":
            self.video.set(path)
            self.out_dir.set(os.path.dirname(path))
            return
        self.src.set(path)
        self.out.set(default_output(path, self.profile.get()))

    def _refresh(self) -> None:
        """Size, estimate and warnings below the fields."""
        hd = self.yt_res.get() == "1080p"
        self._yt_note.configure(text="Shorter video. When you get it back from YouTube, download the 1080p version."
                                if hd else
                                "The safest choice. When you get it back from YouTube, download the 720p version.")
        path = self.src.get()
        self._estimate.configure(text="")
        if not os.path.isfile(path):
            self._src_info.configure(text="This file does not exist." if path else "Press Open or Ctrl+O.",
                                     text_color=RED if path else TEXT3)
            return
        size = os.path.getsize(path)
        replaces = os.path.isfile(self.out.get()) and self.out.get() != self._result_path
        self._src_info.configure(text=fmt_bytes(size) + ("  -  this video exists and will be replaced" if replaces
                                                         else ""), text_color=AMBER if replaces else TEXT2)
        p = PROFILES[self.profile.get()]
        if p.youtube:
            g = robust.Geometry(*robust.snap(0, 1080 if hd else 720, p.block))
            seconds = (robust.HEADER_FRAMES + g.frames_for(size)) / p.fps
            text = f"About {fmt_duration(seconds)} of video and {fmt_bytes(size * p.size_factor)}, less if it compresses."
            color = TEXT2
            if seconds > robust.MAX_HOURS * 3600:
                text += " YouTube rejects videos over 12 hours: " + (
                    "split the file." if hd else "use 1080p or split the file.")
                color = RED
            elif seconds > 900:
                text += " Over 15 minutes YouTube wants a verified account."
                color = AMBER
            self._estimate.configure(text=text, text_color=color)

    def _check_engine(self) -> None:
        try:
            find_ffmpeg(self.ffmpeg.get())
            self._engine_label.configure(text="\u25cf  engine ready", text_color=GREEN)
        except YTBackupError:
            self._engine_label.configure(text="\u25cf  ffmpeg not found", text_color=RED)

    def _browse_input(self) -> None:
        if self._running or self._page == "Settings":
            return
        videos = [("Videos", "*.mp4 *.webm *.mkv *.mov"), ("All files", "*.*")]
        path = filedialog.askopenfilename(parent=self, title="Choose a file" if self._page == "Encode" else
                                          "Choose a video", filetypes=videos if self._page == "Decode" else ())
        if path:
            self._open(path)

    def _browse_output(self) -> None:
        current = self.out.get()
        path = filedialog.asksaveasfilename(parent=self, defaultextension=".mp4", filetypes=[("MP4 video", "*.mp4")],
                                            initialdir=os.path.dirname(current), initialfile=os.path.basename(current))
        if path:
            self.out.set(os.path.normpath(path))

    def _browse_folder(self) -> None:
        path = filedialog.askdirectory(parent=self, initialdir=self.out_dir.get())
        if path:
            self.out_dir.set(os.path.normpath(path))

    def _browse_ffmpeg(self) -> None:
        path = filedialog.askopenfilename(parent=self, title="Choose ffmpeg")
        if path:
            self.ffmpeg.set(os.path.normpath(path))

    def _inspect(self) -> None:
        path, ffmpeg = self.video.get(), self.ffmpeg.get()
        self._contents.configure(text="Looking...")

        def work() -> None:
            try:
                h = inspect_video(path, ffmpeg).header
                text = "No YTBackup data found in this video." if not h else (
                    f"{h.name}  -  {fmt_bytes(h.file_size)}, "
                    f"{'YouTube-safe' if h.youtube else 'local format'}{', password needed' if h.encrypted else ''}")
            except (YTBackupError, OSError) as e:
                text = str(e)
            self._events.put(("contents", (path, text)))
        threading.Thread(target=work, daemon=True).start()

    # ----------------------------------------------------------------- jobs --
    @property
    def _running(self) -> bool:
        return self._job is not None

    def _start(self) -> None:
        if self._running:
            self._cancel()
            return
        if self._page == "Settings":
            return
        self._save_settings()
        job = Progress(lambda d, t, s: self._events.put(("progress", (d, t, s))),
                       lambda line: self._events.put(("log", line)))
        try:
            work = self._encode_job(job) if self._page == "Encode" else self._decode_job(job)
        except ValueError:
            self._finish("failed", "Block size, frames per second and CRF must be whole numbers.")
            return

        def run() -> None:
            try:
                self._events.put(("done", work()))
            except Cancelled:
                self._events.put(("cancelled", ""))
            except (YTBackupError, OSError, MemoryError) as e:
                self._events.put(("failed", str(e) or "Not enough memory."))
            except Exception as e:  # a bug must not leave the window waiting forever
                self._events.put(("failed", f"Unexpected problem: {type(e).__name__}: {e}"))

        self._job, self._outcome = job, "run"
        self._stage, self._done, self._total = "", 0, 0
        self._job_start = self._stage_start = time.monotonic()
        self._shown = 0.0
        self._thread = threading.Thread(target=run, daemon=True)
        self._thread.start()
        self._draw_status()

    def _encode_job(self, job: Progress):
        p = PROFILES[self.profile.get()]
        o = EncodeOptions(self.src.get(), self.out.get(), p.key, compress=self.compress.get(),
                          password=self.enc_password.get(), sidecar=self.sidecar.get(), ffmpeg=self.ffmpeg.get())
        o.width, o.height = RESOLUTIONS[self.yt_res.get() if p.youtube else self.local_res.get()]
        if p.key == "local-x264":
            o.block, o.fps, o.crf = int(self.block.get()), int(self.local_fps.get()), int(self.crf.get())
            o.ecc = self.ecc.get()

        def work():
            r = encode_file(o, job)
            text = f"{fmt_bytes(r.size)}, {fmt_duration(r.frames / r.header.fps)} of video"
            return r.path, True, text, " ".join(r.warnings)
        return work

    def _decode_job(self, job: Progress):
        o = DecodeOptions(self.video.get(), self.out_dir.get(), overwrite=self.overwrite.get(), gpu=self.gpu.get(),
                          password=self.dec_password.get(), ffmpeg=self.ffmpeg.get())

        def work():
            r = decode_video(o, job)
            text = fmt_bytes(r.size)
            if r.stats:
                text += f", {r.stats.corrected} bytes repaired" if r.stats.corrected else ", nothing needed repair"
            warning = ("The SHA-256 does not match: this file is damaged." if r.hash_mismatch else
                       "" if r.verified else "The video holds no SHA-256 to compare with.")
            return r.path, r.verified, text, warning
        return work

    def _cancel(self) -> None:
        if self._job and not self._job.cancelled:
            self._job.cancel()
            self._write_log("cancelling...")

    def _finish(self, outcome: str, data) -> None:
        self._job, self._outcome = None, outcome
        self._detail.configure(text_color=TEXT2)
        took = f"Took {fmt_duration(time.monotonic() - self._job_start)}" if self._job_start else ""
        self._stats.configure(text=took)
        if outcome == "done":
            path, verified, text, warning = data
            self._result_path = path
            self._verified = verified
            self._summary = f"{path}\n{text}" + ("\nSHA-256 verified" if verified else "")
            self._detail.configure(text=f"{os.path.basename(path)}\n{text}" + (f"\n\n{warning}" if warning else ""),
                                   text_color=AMBER if warning else TEXT2)
            self._write_log(f"done: {path}")
        else:
            self._detail.configure(text=data or "Nothing was kept.", text_color=RED if data else TEXT2)
            self._write_log(("error: " + data) if data else "cancelled")
        self._draw_status()
        self._refresh()

    # --------------------------------------------------------------- status --
    def _tick(self) -> None:
        progress = None
        try:
            while True:
                kind, data = self._events.get_nowait()
                if kind == "progress":
                    progress = data
                elif kind == "log":
                    self._write_log(data)
                elif kind == "contents":
                    if data[0] == self.video.get():
                        self._contents.configure(text=data[1])
                else:
                    self._finish(kind, data)
        except queue.Empty:
            pass
        if self._closing and not self._running:
            self.destroy()
            return
        if self._running:
            if progress:
                self._done, self._total, stage = progress
                if stage != self._stage:
                    self._stage, self._stage_start, self._shown = stage, time.monotonic(), 0.0
            self._draw_run()
        self.after(40 if self._running else 100, self._tick)

    def _draw_run(self) -> None:
        now = time.monotonic()
        title, text = next((v for k, v in STAGES.items() if self._stage.startswith(k)),
                           ("Starting", "Preparing the video engine."))
        known = self._total > 1
        fraction = min(1.0, self._done / self._total) if known else 0.0
        self._shown += (fraction - self._shown) * 0.35
        if known:
            self._ring.show(self._shown, f"{self._shown * 100:.0f}%", "of this step")
        else:
            self._ring.show(None, "", "working", spin=now % 1.2 / 1.2)
        self._headline.configure(text=title)
        self._detail.configure(text=text, text_color=TEXT2)
        spent = now - self._stage_start
        left = fmt_duration(spent * (1 - fraction) / fraction) if fraction > 0.02 and spent > 1.5 else "estimating..."
        frames = "ideo" in self._stage
        amount = (f"{self._done:,} / {self._total:,} frames" if frames else
                  f"{fmt_bytes(self._done)} / {fmt_bytes(self._total)}") if known else "-"
        self._stats.configure(text=f"Elapsed: {fmt_duration(now - self._job_start)}\n"
                                   f"Left in this step: {left}\n{amount}")

    def _draw_status(self) -> None:
        """Everything that changes between idle, running and finished."""
        verified = getattr(self, "_verified", True)
        chip, color, back = {
            "idle": ("Idle", TEXT2, FIELD), "run": ("Working", ACCENT_HI, ACCENT_BG),
            "done": ("Done", GREEN, GREEN_BG) if verified else ("Check", AMBER, AMBER_BG),
            "failed": ("Failed", RED, RED_BG), "cancelled": ("Stopped", AMBER, AMBER_BG)}[self._outcome]
        self._chip.configure(text=chip, text_color=color, fg_color=back)
        self._actions.pack_forget()
        if self._outcome == "idle":
            self._ring.show(0.0, "0%", "ready")
            self._headline.configure(text="Ready when you are")
            self._detail.configure(text="Choose the video and press Decode. The damage YouTube did is repaired, then "
                                        "the file is checked against its SHA-256." if self._page == "Decode" else
                                   "Choose a file, pick a profile and press Encode. The result is decoded again and "
                                   "compared with the original.")
        elif self._outcome != "run":
            mark, title = {"done": ("check", "Verified - byte identical" if verified else "Done - not verified"),
                           "failed": ("cross", "Could not finish"), "cancelled": ("stop", "Cancelled")}[self._outcome]
            self._ring.show(1.0, "", "", color, color, mark)
            self._headline.configure(text=title)
            if self._outcome == "done":
                self._actions.pack(fill="x", pady=(12, 0))
        self._hint.configure(text="Esc cancels. Nothing half-finished is kept." if self._running else
                             "Ctrl+O opens a file, Ctrl+Enter starts. Verification runs automatically.")
        if self._running:
            self._go.configure(text="Cancel", fg_color=RED_BG, hover_color="#552830", text_color=RED, state="normal")
        else:
            self._go.configure(text="Decode video" if self._page == "Decode" else "Encode video", fg_color=ACCENT,
                               hover_color=ACCENT_HI, text_color="white",
                               state="disabled" if self._page == "Settings" else "normal")

    def _write_log(self, line: str) -> None:
        self._log.configure(state="normal")
        self._log.insert("end", line.rstrip() + "\n")
        self._log.configure(state="disabled")
        self._log.see("end")

    def _reveal(self) -> None:
        if WINDOWS:
            subprocess.Popen(f'explorer /select,"{os.path.normpath(self._result_path)}"')
        else:
            subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", os.path.dirname(self._result_path)])

    def _copy(self) -> None:
        self.clipboard_clear()
        self.clipboard_append(self._summary)

    def _close(self) -> None:
        self._save_settings()
        if self._running:
            self._closing = True  # the running job cleans up first
            self._cancel()
        else:
            self.destroy()


def main(open_file: str = "") -> int:
    App(open_file).mainloop()
    return 0
