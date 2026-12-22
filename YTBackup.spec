# PyInstaller recipe for a single-file window program:
#   python -m pip install pyinstaller
#   python -m PyInstaller --noconfirm YTBackup.spec      ->  dist/YTBackup
from PyInstaller.utils.hooks import collect_data_files

a = Analysis(
    ["ytbackup/__main__.py"],
    pathex=["."],
    datas=[("ytbackup/assets", "ytbackup/assets"), *collect_data_files("customtkinter"),
           *collect_data_files("imageio_ffmpeg")],
    hiddenimports=["imageio_ffmpeg"],
    excludes=["imageio", "cv2", "pygame", "scipy", "matplotlib", "pytest"],
)
exe = EXE(PYZ(a.pure), a.scripts, a.binaries, a.datas, name="YTBackup", icon="ytbackup/assets/app.ico",
          console=False, upx=False)
