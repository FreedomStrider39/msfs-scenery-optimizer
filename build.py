#!/usr/bin/env python3
"""build.py - package Scenery Optimizer as a single Windows .exe (PyInstaller).

    python build.py            build dist/SceneryOptimizer.exe
    python build.py --clean    also remove build/ and dist/ first

The version stamped into the exe comes from updater.APP_VERSION. Release
workflow: bump APP_VERSION -> python build.py -> commit -> push -> create a
GitHub release tagged vX.Y.Z and attach dist/SceneryOptimizer.exe. Installed
copies then pick it up automatically (see updater.py).
"""

from __future__ import annotations

import argparse
import hashlib
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from updater import APP_VERSION, ASSET_NAME  # noqa: E402

DIST = HERE / "dist"
BUILD = HERE / "build"


def make_icon(path: Path) -> None:
    """Draw the 'SO' gradient icon (matches the dashboard logo) as a multi-size .ico."""
    from PIL import Image, ImageDraw, ImageFont

    size = 256
    c1, c2 = (0x4D, 0x8D, 0xFF), (0x7C, 0x5C, 0xFF)
    grad = Image.new("RGBA", (size, size))
    px = grad.load()
    for y in range(size):
        for x in range(size):
            t = (x + y) / (2 * (size - 1))
            px[x, y] = tuple(int(c1[i] + (c2[i] - c1[i]) * t) for i in range(3)) + (255,)
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).rounded_rectangle([8, 8, size - 8, size - 8], radius=58, fill=255)
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    img.paste(grad, (0, 0), mask)

    font = None
    for cand in (r"C:\Windows\Fonts\segoeuib.ttf", r"C:\Windows\Fonts\arialbd.ttf"):
        try:
            font = ImageFont.truetype(cand, 112)
            break
        except OSError:
            continue
    if font is None:
        font = ImageFont.load_default()
    d = ImageDraw.Draw(img)
    box = d.textbbox((0, 0), "SO", font=font)
    w, h = box[2] - box[0], box[3] - box[1]
    d.text(((size - w) / 2 - box[0], (size - h) / 2 - box[1] - 4), "SO", font=font, fill=(255, 255, 255, 255))

    path.parent.mkdir(parents=True, exist_ok=True)
    img.save(path, format="ICO",
             sizes=[(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (24, 24), (16, 16)])


def write_version_file(path: Path) -> None:
    parts = [int(x) for x in APP_VERSION.split(".")][:4]
    while len(parts) < 4:
        parts.append(0)
    v = tuple(parts)
    path.write_text(f"""VSVersionInfo(
  ffi=FixedFileInfo(filevers={v}, prodvers={v}, mask=0x3f, flags=0x0, OS=0x40004, fileType=0x1, subtype=0x0, date=(0, 0)),
  kids=[
    StringFileInfo([StringTable('040904B0', [
      StringStruct('CompanyName', 'FreedomStrider39'),
      StringStruct('FileDescription', 'Scenery Optimizer - MSFS 2024 texture downscaler'),
      StringStruct('FileVersion', '{APP_VERSION}'),
      StringStruct('InternalName', 'SceneryOptimizer'),
      StringStruct('OriginalFilename', '{ASSET_NAME}'),
      StringStruct('ProductName', 'Scenery Optimizer'),
      StringStruct('ProductVersion', '{APP_VERSION}')])]),
    VarFileInfo([VarStruct('Translation', [1033, 1200])])
  ]
)
""", encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser(description="Build SceneryOptimizer.exe")
    ap.add_argument("--clean", action="store_true", help="remove build/ and dist/ first")
    args = ap.parse_args()

    if args.clean:
        for d in (BUILD, DIST):
            if d.exists():
                shutil.rmtree(d)

    assets = HERE / "assets"
    icon = assets / "icon.ico"
    make_icon(icon)
    version_file = BUILD / "version_info.txt"
    BUILD.mkdir(parents=True, exist_ok=True)
    write_version_file(version_file)

    texconv = HERE / "tools" / "texconv.exe"
    if not texconv.exists():
        print(f"error: {texconv} is missing", file=sys.stderr)
        return 2

    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm", "--clean", "--onefile", "--windowed",
        "--name", "SceneryOptimizer",
        "--icon", str(icon),
        "--version-file", str(version_file),
        "--add-data", f"{texconv};tools",
        "--exclude-module", "tkinter",
        "--exclude-module", "unittest",
        "--exclude-module", "pydoc",
        "--exclude-module", "matplotlib",
        "--exclude-module", "pytest",
        "--distpath", str(DIST),
        "--workpath", str(BUILD / "pyi"),
        "--specpath", str(BUILD),
        str(HERE / "app.py"),
    ]
    print(f"Building Scenery Optimizer v{APP_VERSION} with PyInstaller …")
    rc = subprocess.call(cmd, cwd=str(HERE))
    if rc != 0:
        print(f"PyInstaller failed (exit {rc})", file=sys.stderr)
        return rc

    exe = DIST / ASSET_NAME
    if not exe.exists():
        print(f"error: expected output {exe} was not produced", file=sys.stderr)
        return 2
    digest = hashlib.sha256(exe.read_bytes()).hexdigest()
    print(f"\nBuilt  : {exe}")
    print(f"Size   : {exe.stat().st_size / (1024 * 1024):.1f} MB")
    print(f"Version: {APP_VERSION}")
    print(f"SHA-256: {digest}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
