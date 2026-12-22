"""YTBackup: keep any file inside a video that survives YouTube."""

__version__ = "3.0.0"

from .common import Cancelled, Progress, YTBackupError
from .engine import (PROFILES, DecodeOptions, DecodeResult, EncodeOptions, EncodeResult, decode_video, encode_file,
                     inspect_video)

__all__ = ["PROFILES", "Cancelled", "DecodeOptions", "DecodeResult", "EncodeOptions", "EncodeResult", "Progress",
           "YTBackupError", "decode_video", "encode_file", "inspect_video", "__version__"]
