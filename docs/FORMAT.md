# YTBackup video format

The C++ and the Python edition write and read exactly the same videos. This
file is the complete description, enough to write another decoder.

All integers are little-endian. Bits are taken from bytes most significant bit
first. A white cell is a 1, a black cell is a 0.

| header version | name | made for |
| --- | --- | --- |
| 3 | YouTube-safe | upload to YouTube and download later |
| 2 | classic | disks and cloud drives that keep the file unchanged |

## From file to payload

1. The SHA-256 of the original file is stored in the header.
2. The file is compressed when that makes it at least 0.1% smaller.
   Method 0 = stored, 1 = DEFLATE (zlib stream), 2 = LZMS.
3. With a password, the result is encrypted.

What is left is the *payload*. The decoder goes the same way back and finally
compares the SHA-256.

**LZMS** is part of Windows (`cabinet.dll`, `COMPRESS_ALGORITHM_LZMS`, buffer
mode, 32 MiB block size). The payload is a list of chunks of at most 32 MiB:
`u32 original size`, `u32 packed size`, data. Equal sizes mean the chunk is
stored as it is.

**Encryption** is AES-256-CTR with a 128-bit big-endian counter. The key is
PBKDF2-HMAC-SHA256 of the UTF-8 password with 200,000 iterations. The payload is

    salt (16)  initial counter (16)  SHA-256 of the plaintext (32)  ciphertext

and the first 64 bytes are repeated in the header. The file name, the sizes and
the SHA-256 of the original stay readable. The SHA-256 detects a wrong password
and damage. It is not a keyed signature, so it does not prove who made the
video.

## Header (420 bytes)

| offset | size | field |
| --- | --- | --- |
| 0 | 8 | `YTBACKUP` |
| 8 | 1 | version: 2 or 3 |
| 9 | 1 | flags: 1 Hamming ECC, 2 SHA-256 stored, 4 header frames present, 8 DEFLATE, 16 color, 32 encrypted |
| 10 | 1 | block size in pixels |
| 11 | 1 | v3: Reed-Solomon parity bytes per codeword |
| 12 | 4 | frame width |
| 16 | 4 | frame height |
| 20 | 4 | frames per second |
| 24 | 8 | size of the original file in bits |
| 32 | 8 | number of coded bits |
| 40 | 2 | length of the file name |
| 42 | 256 | file name, UTF-8 |
| 298 | 32 | SHA-256 of the original file |
| 330 | 4 | compression method |
| 334 | 8 | payload size in bytes |
| 342 | 4 | CRC-32 of bytes 0-341 |
| 346 | 2 | v3: frames per group |
| 348 | 4 | reserved, 0 |
| 352 | 16 | encryption salt |
| 368 | 16 | encryption counter start |
| 384 | 32 | SHA-256 of the plaintext payload |
| 416 | 4 | CRC-32 of bytes 346-415 |

The header is stored in the pixels. Copies are in the MP4 `comment` tag
(base64) and, in readable form, in `<video>.mp4.meta.json`. YouTube removes the
tag, and nobody has to keep the JSON file: the pixels are enough.

## YouTube-safe frames (version 3)

Frame sizes are 1280x720, 1920x1080, 2560x1440 or 3840x2160. The standard
settings are 8-pixel blocks, 15 frames per second, 64 parity bytes and groups
of 64 frames.

A grid of 160 x 90 cells lies over the frame. The first two rows are the *tag*;
everything below carries the header or the payload.

**Noise.** Large areas of one color would compress in unpredictable ways, so all
cells are XORed with pseudo-random bits. `noise(seed)` is a splitmix64 stream:

    state = seed * 0x9E3779B97F4A7C15 + 0xD1B54A32D192ED03      (mod 2^64)
    next:   z = (state += 0x9E3779B97F4A7C15)
            z = (z ^ (z >> 30)) * 0xBF58476D1CE4E5B9
            z = (z ^ (z >> 27)) * 0x94D049BB133111EB
            return z ^ (z >> 31)

**Tag (320 cells).** 64 bits: `value` (32) and CRC-32 of `"YTB3"` + value as
u32 (32), highest bit first, repeated 5 times. Cell *i* is XORed with the top
bit of the *i*-th number of `noise(0x7461)`. Value `0x80000000` marks a header
frame; any other value is the number of the payload frame, starting at 0.

**Header frames (the first 30).** The 3360 header bits are repeated over the
160 x 88 cells below the tag and XORed with the top bits of `noise(0x6864)`. The
reader adds up the brightness of all copies in all frames before deciding.

**Payload frames.** The area below the tag is divided into cells of the block
size: `cols = width / block`, `rows = (height - top) / block` with
`top = height / 90 * 2`. A frame carries `F = cols * rows / 8` bytes.

A group of `G` frames holds `C = F * G / 255` Reed-Solomon codewords
(rounded down) of 255 bytes:

* RS(255, 255 - parity) over GF(256), polynomial 0x11D, first root alpha^0,
  parity bytes at the end
* the payload fills the codewords one after another; the last group is padded
  with zeros
* byte *j* of codeword *c* goes to position `j * C + c` of the group, so a lost
  frame costs every codeword only a few bytes
* frame *n* is XORed with the bytes of `noise(n + 1)`, 8 little-endian bytes per
  number

With the standard settings a 720p group holds 84,231 payload bytes.

**Reading.** The reader averages every cell. When the video has another
resolution, cell borders fall inside pixels and the outer 15% of each cell is
ignored. The threshold is the middle between the average dark and the average
bright cell of the frame. Frames are placed by their tag, so missing, repeated
and extra frames do no harm; bytes of missing frames are erasures. A codeword
is repaired while `2 * errors + erasures <= parity`. If that fails, the bytes
with the least certain cells are treated as erasures and it is tried again. If
any codeword stays broken, the decoder reports an error and writes no file.

## Classic frames (version 2)

The frame size is a multiple of `lcm(block, 16)`. Every cell of `block` pixels
is one bit, `(width / block) * (height / block)` bits per frame, row by row. The
stream continues from frame to frame without gaps.

* **Hamming(7,4)**, optional: the bits `d0 d1 d2 d3` become
  `p1 p2 d0 p4 d1 d2 d3` with `p1 = d0^d1^d3`, `p2 = d0^d2^d3`,
  `p4 = d1^d2^d3`. One wrong bit in seven is repaired.
* **Header frames**: the header with Hamming coding in 4-pixel blocks, whatever
  the payload uses, padded with zeros to whole frames.
* **16 colors**, optional and experimental: 4 bits per block. The low two bits
  select the brightness (16, 89, 162, 235), the high two bits the chroma pair
  ((188,188), (178,68), (68,68), (68,188)), both in Gray code. Header frames
  stay black and white.

The `comment` tag, the header frames and the JSON file hold the same settings; a
decoder can use whichever it finds.

The very first Python version wrote no header frames. Its `comment` tag is
`YTBackup:` followed by URL-safe base64 of the JSON settings. The Python edition
still reads such videos.
