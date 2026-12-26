"""Build single-file GUI exe with PyInstaller (deps isolated in .build-deps)."""
import os
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEPS = ROOT / ".build-deps"
SRC = ROOT / "app_src"
ASSETS = ROOT / "assets"
DIST = ROOT / "dist"
BUILD = ROOT / "build"

sys.path.insert(0, str(DEPS))
sys.path.insert(0, str(SRC))

EXE_NAME = "WorkBuddy分身管家"


def main():
    import PyInstaller.__main__

    # clean previous
    for d in (BUILD, DIST):
        if d.exists():
            shutil.rmtree(d, ignore_errors=True)
    args = [
        str(SRC / "main.py"),
        "--noconfirm",
        "--clean",
        "--onefile",
        "--windowed",
        "--name",
        EXE_NAME,
        "--icon",
        str(ASSETS / "manager.ico"),
        "--add-data",
        f"{ASSETS};assets",
        "--paths",
        str(DEPS),
        "--paths",
        str(SRC),
        "--distpath",
        str(DIST),
        "--workpath",
        str(BUILD),
        "--specpath",
        str(BUILD),
        "--hidden-import",
        "pystray._win32",
        "--hidden-import",
        "pystray._util.win32",
        "--hidden-import",
        "PIL._tkinter_finder",
        "--hidden-import",
        "PIL.ImageTk",
        "--collect-submodules",
        "pystray",
        "--exclude-module",
        "numpy",
        "--exclude-module",
        "pandas",
        "--exclude-module",
        "matplotlib",
        "--exclude-module",
        "scipy",
        "--exclude-module",
        "torch",
        "--log-level",
        "WARN",
    ]
    t0 = time.time()
    print("Running PyInstaller...")
    PyInstaller.__main__.run(args)
    exe = DIST / f"{EXE_NAME}.exe"
    print(f"Built {exe} exists={exe.exists()} size={exe.stat().st_size if exe.exists() else 0} in {time.time()-t0:.1f}s")


if __name__ == "__main__":
    main()
