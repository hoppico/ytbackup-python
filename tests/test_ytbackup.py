"""Self-test. Run from the python folder:

    python -m unittest discover -s tests -v

Everything happens in a temporary folder. The "YouTube" tests re-encode the
video the way YouTube does (lower bitrate, other codec, other resolution).
"""

import os
import sys
import tempfile
import unittest
import unittest.mock

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from ytbackup import classic, compress, crypto, engine, ffmpeg as ff, robust  # noqa: E402
from ytbackup.common import Cancelled, Progress, YTBackupError, sanitize_file_name  # noqa: E402
from ytbackup.engine import DecodeOptions, EncodeOptions, decode_video, encode_file, inspect_video  # noqa: E402
from ytbackup.header import Header  # noqa: E402
from ytbackup.rs import RsCodec  # noqa: E402

FFMPEG = ff.find_ffmpeg()
RNG = np.random.default_rng(7)


def random_bytes(n: int) -> bytes:
    return RNG.integers(0, 256, n, dtype=np.uint8).tobytes()


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(prefix="ytbackup_test_", ignore_cleanup_errors=True)
        cls.dir = cls._tmp.name

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def path(self, name: str) -> str:
        return os.path.join(self.dir, name)

    def make(self, name: str, data: bytes) -> str:
        with open(self.path(name), "wb") as f:
            f.write(data)
        return self.path(name)

    def decode(self, video: str, **options):
        with tempfile.TemporaryDirectory(dir=self.dir) as out:
            r = decode_video(DecodeOptions(video, out, **options))
            with open(r.path, "rb") as f:
                data = f.read()
            self.assertEqual(os.listdir(out), [os.path.basename(r.path)])  # no leftovers
            return r, data

    def reencode(self, src: str, dst: str, *args: str) -> str:
        r = ff.run(FFMPEG, "-v", "error", "-y", "-i", src, "-map_metadata", "-1", *args, self.path(dst))
        self.assertEqual(r.returncode, 0, r.stderr)
        return self.path(dst)


class Units(unittest.TestCase):
    def test_reed_solomon_limits(self):
        rs = RsCodec(64)
        data = RNG.integers(0, 256, (60, rs.data), dtype=np.uint8)
        good = np.concatenate([data, rs.remainder(data)], axis=1)
        for errors, erasures, repairable in ((0, 0, True), (32, 0, True), (0, 64, True), (20, 24, True), (33, 0, False)):
            bad, lost = good.copy(), np.zeros(good.shape, bool)
            for i in range(len(bad)):
                pos = RNG.permutation(255)[:errors + erasures]
                bad[i, pos] ^= RNG.integers(1, 256, pos.size, dtype=np.uint8)
                lost[i, pos[errors:]] = True
            result = rs.decode(bad, lost)
            self.assertEqual(bool((result >= 0).all()), repairable, (errors, erasures))
            self.assertEqual(np.array_equal(bad, good), repairable, (errors, erasures))

    def test_hamming_repairs_one_bit_per_word(self):
        data = np.arange(256, dtype=np.uint8)
        bits = classic.hamming_encode(data).copy()
        for i in range(7):
            broken = bits.reshape(-1, 7).copy()
            broken[:, i] ^= 1
            np.testing.assert_array_equal(classic.hamming_decode(broken.reshape(-1)), data)

    def test_header_round_trip(self):
        h = Header(version=3, name="übung ✓.bin", width=1280, height=720, pixel_size=8, data_bits=800,
                   payload_size=100, sha256=bytes(range(32)), rs_parity=64, group_frames=64, encrypted=True,
                   enc_salt=b"s" * 16, enc_nonce=b"n" * 16, enc_tag=b"t" * 32)
        self.assertEqual(Header.from_comment(h.to_comment()), h)
        raw = bytearray(h.pack())
        raw[60] ^= 1
        self.assertIsNone(Header.unpack(bytes(raw)))
        self.assertIsNone(Header.from_comment("just a comment"))

    def test_aes_ctr_known_answer(self):
        # NIST SP 800-38A, F.5.5
        ctr = crypto.AesCtr(bytes.fromhex("603deb1015ca71be2b73aef0857d77811f352c073b6108d72d9810a30914dff4"),
                            bytes.fromhex("f0f1f2f3f4f5f6f7f8f9fafbfcfdfeff"))
        plain = bytes.fromhex("6bc1bee22e409f96e93d7e117393172aae2d8a571e03ac9c9eb76fac45af8e51")
        self.assertEqual(ctr.apply(plain).hex(), "601ec313775789a5b7a7f504bbf3d228f443e3ca4d62b59aca84e990cacaf5c5")
        ctr.close()

    def test_aes_counter_carries_over(self):
        key = bytes(32)
        whole = crypto.AesCtr(key, b"\x00" * 8 + b"\xff" * 8)
        stream = whole.apply(bytes(48))
        late = crypto.AesCtr(key, (1 << 64).to_bytes(16, "big"))
        self.assertEqual(stream[16:], late.apply(bytes(32)))

    def test_hostile_file_names(self):
        self.assertEqual(sanitize_file_name("..\\..\\evil.exe", "x"), "_.._evil.exe")
        self.assertEqual(sanitize_file_name("con.txt", "x"), "_con.txt")
        self.assertEqual(sanitize_file_name(" .. ", "x"), "x")


class YouTube(Base):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.data = random_bytes(400_000)
        with open(os.path.join(cls.dir, "data.bin"), "wb") as f:
            f.write(cls.data)
        cls.video = encode_file(EncodeOptions(os.path.join(cls.dir, "data.bin"),
                                              os.path.join(cls.dir, "yt.mp4"))).path

    def check(self, video: str, repaired: bool | None = None):
        r, data = self.decode(video)
        self.assertTrue(r.verified)
        self.assertEqual(data, self.data)
        return r

    def test_h264_low_bitrate(self):
        self.check(self.reencode(self.video, "a.mp4", "-c:v", "libx264", "-preset", "faster", "-b:v", "1000k"))

    def test_vp9(self):
        self.check(self.reencode(self.video, "b.webm", "-c:v", "libvpx-vp9", "-deadline", "realtime", "-cpu-used",
                                 "8", "-b:v", "1500k"))

    def test_other_resolutions(self):
        for size in ("854:480", "1920:1080", "1270:720"):
            with self.subTest(size=size):
                self.check(self.reencode(self.video, f"c{size[:3]}.mp4", "-vf", f"scale={size},setsar=1", "-c:v",
                                         "libx264", "-preset", "faster", "-crf", "20"))

    def test_missing_frames(self):
        r = self.check(self.reencode(self.video, "d.mp4", "-vf", "select='mod(n,40)'", "-fps_mode", "vfr", "-c:v",
                                     "libx264", "-preset", "faster", "-crf", "23"))
        self.assertGreater(r.stats.frames_missing, 0)
        self.assertGreater(r.stats.corrected, 0)

    def test_hopeless_damage_is_an_error_not_a_bad_file(self):
        bad = self.reencode(self.video, "e.mp4", "-vf", "scale=320:180", "-c:v", "libx264", "-crf", "45")
        out = self.path("nothing")
        with self.assertRaises(YTBackupError):
            decode_video(DecodeOptions(bad, out))
        self.assertFalse(os.path.isdir(out) and os.listdir(out))

    def test_twelve_hour_limit(self):
        with unittest.mock.patch.object(robust, "MAX_HOURS", 0.0001):
            with self.assertRaisesRegex(YTBackupError, "12 hours"):
                encode_file(EncodeOptions(self.path("data.bin"), self.path("long.mp4")))
        self.assertFalse(os.path.exists(self.path("long.mp4")))

    def test_cancel_leaves_nothing(self):
        def stop(done, _total, stage):
            if stage == "Encoding video" and done > 40:
                progress.cancel()
        progress = Progress(stop)
        with self.assertRaises(Cancelled):
            encode_file(EncodeOptions(self.path("data.bin"), self.path("stop.mp4")), progress)
        self.assertFalse([n for n in os.listdir(self.dir) if n.startswith("stop")])


class Content(Base):
    def test_password_compression_and_unicode_name(self):
        text = "".join(f"line {i}\n" for i in range(20000)).encode()
        src = self.make("نمونه ü.txt", text)
        r = encode_file(EncodeOptions(src, self.path("enc.mp4"), password="pässword"))
        self.assertLess(r.header.payload_size, len(text))
        self.assertTrue(inspect_video(r.path).header.encrypted)
        for wrong in ("", "nope"):
            with self.assertRaises(YTBackupError):
                self.decode(r.path, password=wrong)
        d, data = self.decode(r.path, password="pässword")
        self.assertEqual((os.path.basename(d.path), data), ("نمونه ü.txt", text))

    def test_tiny_and_empty_files(self):
        for size in (0, 1, 191):
            with self.subTest(size=size):
                r = encode_file(EncodeOptions(self.make("s.bin", b"\x5a" * size), self.path("s.mp4")))
                self.assertEqual(self.decode(r.path)[1], b"\x5a" * size)

    @unittest.skipUnless(compress.HAVE_LZMS, "Windows only")
    def test_lzms_damage_is_detected(self):
        src = self.make("l.txt", b"abcdefgh" * 50000)
        compress.compress_file(src, self.path("l.pack"), 2, Progress())
        with open(self.path("l.pack"), "r+b") as f:
            f.truncate(os.path.getsize(self.path("l.pack")) - 5)
        with self.assertRaises(YTBackupError):
            compress.decompress_file(self.path("l.pack"), self.path("l.out"), 2, Progress())

    def test_plain_video_is_refused(self):
        video = self.path("plain.mp4")
        ff.run(FFMPEG, "-v", "error", "-f", "lavfi", "-i", "testsrc=s=640x360:d=1", video)
        with self.assertRaisesRegex(YTBackupError, "No YTBackup data"):
            self.decode(video)


class Local(Base):
    def test_profiles(self):
        data = random_bytes(60_000)
        src = self.make("local.bin", data)
        for options in ({"profile": "local-x264"}, {"profile": "local-x264", "ecc": False, "crf": 18},
                        {"profile": "local-x264", "color": True, "block": 8, "crf": 18},
                        {"profile": "local-gpu", "password": "x"}):
            with self.subTest(options):
                r = encode_file(EncodeOptions(src, width=640, height=360, **options))
                self.assertTrue(r.path.endswith(".LOCAL-ONLY.mp4"))
                self.assertIn(engine.LOCAL_WARNING, r.warnings)
                self.assertEqual(self.decode(r.path, password=options.get("password", ""))[1], data)

    def test_header_inside_the_picture_is_enough(self):
        data = random_bytes(20_000)
        r = encode_file(EncodeOptions(self.make("h.bin", data), profile="local-x264", width=640, height=360,
                                      sidecar=False))
        bare = self.reencode(r.path, "bare.mp4", "-c", "copy")
        self.assertEqual(inspect_video(bare).source, "video header")
        self.assertEqual(self.decode(bare)[1], data)


if __name__ == "__main__":
    unittest.main()
