# YTBackup for Python

Keep any file inside a video. The file becomes large black and white blocks in
a normal MP4. Upload it to YouTube, download it later, and get the file back
byte for byte.

![The window while encoding](docs/window.png)

* survives YouTube's re-encoding: Reed-Solomon error correction, numbered frames
* every new video is decoded again and compared (SHA-256) before it counts as done
* a video that is too damaged gives a clear error, never a broken file
* lossless compression and AES-256 password protection, both optional
* window and command line; uses the GPU when there is one
* reads and writes the same videos as the [C++ edition](https://github.com/hoppico/ytbackup-cpp)

## Install

Python 3.10 or newer. ffmpeg comes with the packages.

```
python -m venv .venv
.venv\Scripts\activate
python -m pip install -r requirements.txt
python -m ytbackup
```

`python -m ytbackup` without arguments opens the window.

Developed and tested on Windows 11 with Python 3.12. The code avoids
Windows-only features where it can, but **Linux and macOS are untested**. There,
new videos use DEFLATE instead of LZMS, and videos compressed with LZMS (the
default on Windows) cannot be opened.

## Window

* **Encode**: open a file, pick a profile, press *Encode video*. The page shows
  the expected length and size of the video.
* **Decode**: open the video, press *Decode video*. *What is inside?* shows the
  hidden file without decoding it. All settings are read from the video.
* **Settings**: another ffmpeg, GPU decoding, the `.meta.json` file.

Ctrl+O opens a file, Ctrl+Enter starts, Esc cancels. Settings are saved in
`%APPDATA%\YTBackup\python-settings.json`; passwords never are.

## Profiles

| profile | `--profile` | video size* | |
| --- | --- | --- | --- |
| **YouTube** | `youtube` | 4.7x | default; GPU H.264, or x264 without a GPU |
| YouTube Compact | `compact` | 4.0x | x264, slower |
| YouTube Mini | `mini` | 2.2x | AV1, very slow |
| Local AV1 | `local-av1` | about 1.5x | slow |
| Local GPU | `local-gpu` | about 4x | needs a GPU with AV1 encoding, otherwise x264 |
| Local x264 | `local-x264` | about 6.5x | your exact settings |

\* compared with the file after compression, measured with random data

**Never upload a video made with a local profile.** YouTube destroys it. These
videos are named `*.LOCAL-ONLY.mp4` so they are not mixed up.

## YouTube

* Upload the MP4 as it is. Download it **at the resolution you uploaded**, in
  the best quality offered.
* 720p at 15 fps holds about 71 MB per hour of video, 1080p about 160 MB.
* YouTube takes at most 12 hours of video, and 15 minutes from accounts that are
  not verified. A file that needs more than 12 hours is refused before the
  encoding starts; the limit is about 1.9 GB at 1080p.
* Keep another copy of anything important. YouTube can remove videos.

A 1.1 MB file encoded by the C++ edition in this format came back from the real
YouTube byte-identical (720p, 15 fps, 2026-12-22). For the Python edition the
YouTube step was imitated: re-encoding at 0.8 Mbps, to VP9 and to other
resolutions, and with missing frames. Large files and 1080p have not been
through the real YouTube, so try a small file first.

## Command line

```
python -m ytbackup encode photos.7z
python -m ytbackup encode photos.7z video.mp4 --1080p --password -
python -m ytbackup decode video.mp4 --out-dir restored
python -m ytbackup inspect video.mp4
```

`--password -` asks for the password; a password typed in the command itself
stays in the shell history. `encode --help` and `decode --help` list everything.

Exit codes: 0 fine, 1 error, 2 the file does not match its SHA-256, 3 cancelled.

## From your own code

```python
from ytbackup import DecodeOptions, EncodeOptions, Progress, decode_video, encode_file

progress = Progress(on_progress=lambda done, total, stage: print(stage, done, total))
video = encode_file(EncodeOptions("photos.7z", "video.mp4", profile="youtube"), progress)
result = decode_video(DecodeOptions("video.mp4", "restored"), progress)
print(result.path, result.verified)
```

Problems raise `YTBackupError` with a readable message. `progress.cancel()` from
another thread stops the job and removes everything unfinished.

## Speed

20 MB of random data on an 8-core laptop with an NVIDIA GPU: 52 s to encode and
verify, 20 s to decode. The C++ edition is faster. Memory use does not grow with
the size of the file.

## Tests

```
python -m unittest discover -s tests
```

This takes about a minute. It covers the error correction limits, known
AES answers, damaged headers, imitated YouTube re-encodes, missing frames, wrong
passwords, cancelling, and the local profiles.

## One exe

```
python -m pip install pyinstaller
python -m PyInstaller --noconfirm YTBackup.spec
```

The result is `dist\YTBackup.exe` (about 70 MB, ffmpeg included). If you publish
it, add it to a GitHub *release* instead of the repository, and follow the
license of the ffmpeg build inside it (GPL).

## Files

| file | purpose |
| --- | --- |
| `ytbackup/engine.py` | encode, decode, inspect: the public functions |
| `ytbackup/robust.py` | YouTube-safe format |
| `ytbackup/classic.py` | format of the local profiles |
| `ytbackup/rs.py` | Reed-Solomon code for NumPy |
| `ytbackup/header.py` | header in the video, MP4 comment and JSON file |
| `ytbackup/compress.py`, `crypto.py` | LZMS and DEFLATE, AES-256 |
| `ytbackup/ffmpeg.py` | finding and running ffmpeg |
| `ytbackup/gui.py`, `cli.py` | window and command line |
| `docs/FORMAT.md` | complete description of the video format |

## If something goes wrong

* **"No YTBackup data was found"**: the video was made with a local profile or an
  old version and then went through YouTube. The data is lost; encode the
  original file again with a YouTube profile.
* **"The video is too damaged"**: download it again at the original resolution
  and the highest quality.
* **"ffmpeg was not found"**: run the `pip install` line again, or set the
  variable `YTBACKUP_FFMPEG` to the full path of ffmpeg.

## License

[MIT](LICENSE). The packages in `requirements.txt` have their own licenses.
