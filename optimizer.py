#!/usr/bin/env python3
"""
msfs-scenery-optimizer
======================
Downscales DDS textures inside an MSFS (2020/2024) scenery package and rebuilds
the package so it can be dropped straight back into the Community folder.

Handles BC-compressed DDS files (BC1/DXT1, BC3/DXT5, BC5/ATI2/BC5S, BC7,
uncompressed RGBA, ...) and keeps each texture's original pixel format and
full mip chain.

Resize pipeline per texture (verified to avoid two real-world pitfalls):
  1. texconv.exe decodes the original DDS to a straight-alpha RGBA PNG
     (no resizing in texconv: its resize step is alpha-weighted and zeroes the
     RGB of fully transparent texels, which produces dark fringes on decals).
  2. Pillow resizes every channel INDEPENDENTLY (Pillow's RGBA resize would
     premultiply alpha and cause the same problem; the 8-bit PNG mapping of
     SNORM normal maps is order-preserving, so filtering there is equivalent
     to filtering in signed space).
  3. texconv.exe re-encodes the PNG to DDS in the original format and
     regenerates the full mip chain.
Finally layout.json (sizes + FILETIME dates) and the *.dds.json sidecar
SourceFileDate values are refreshed for every resized texture.

Subcommands
-----------
  inspect   Show an inventory of the package's textures and estimate savings.
  optimize  Build an optimized copy of the package (or modify in place).

Examples
--------
  python optimizer.py inspect  --package "D:\\...\\mkstudios-airport-lszh-zurich"
  python optimizer.py optimize --package "D:\\...\\mkstudios-airport-lszh-zurich" ^
                               --out "D:\\out\\mkstudios-airport-lszh-zurich-1k" --cap 1024

Only the Python standard library is required.
"""

from __future__ import annotations

import argparse
import concurrent.futures as futures
import datetime as _dt
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, asdict, field
from pathlib import Path
from typing import Optional

import ktx2  # local module: MSFS 2024 KTX2 container support

# --------------------------------------------------------------------------- #
# Constants
# --------------------------------------------------------------------------- #

HERE = Path(__file__).resolve().parent
DEFAULT_TEXCONV = HERE / "tools" / "texconv.exe"
TEXTURE_EXTS = (".dds", ".ktx2")

# Never shrink a texture below this many pixels on its longest side (hard floor).
MIN_CAP = 512

# Cockpit protection (aircraft packages only): virtual cockpit / cockpit panel /
# instrument screen textures are capped at this size instead of the package cap,
# and left untouched if they are already at or below it. 2K keeps flight-deck
# text readable while 4K/8K cockpit maps still get reduced.
COCKPIT_CAP = 2048

# Aircraft protection: virtual cockpit / cockpit panel / instrument screen
# textures get COCKPIT_CAP instead of the normal cap. Only applied to aircraft
# packages (protect=True).
PROTECT_DIR_TOKENS = {"vc", "cockpit", "panel", "panels", "gauge", "gauges", "instrument",
                      "instruments", "interior", "eis"}
PROTECT_NAME_TOKENS = {"display", "displays", "disp", "screen", "screens", "pfd", "nd", "eicas", "ecam",
                       "mfd", "cdu", "fms", "hud", "efb", "fap", "ife", "gauge", "gauges", "gps"}


def _tokens(s: str) -> set[str]:
    return {t for t in re.split(r"[^a-z0-9]+", s.lower()) if t}


def is_cockpit_texture(rel: str) -> bool:
    """True for virtual-cockpit / cockpit-panel / display-screen textures."""
    parts = rel.replace("\\", "/").lower().split("/")
    for d in parts[:-1]:
        if _tokens(d) & PROTECT_DIR_TOKENS:
            return True
    return bool(_tokens(parts[-1]) & PROTECT_NAME_TOKENS)


def is_aircraft_package(package: Path) -> bool:
    """Aircraft / rotorcraft add-on (as opposed to scenery, traffic, tools...)."""
    try:
        m = json.loads((package / "manifest.json").read_text(encoding="utf-8-sig"))
        ct = str(m.get("content_type", "")).upper()
    except Exception:  # noqa: BLE001
        ct = ""
    if ct in ("AIRCRAFT", "ROTORCRAFT"):
        return True
    if ct in ("SCENERY", "MISC"):
        # scenery packages can contain SimObjects\Airplanes? (static models) - no:
        # treat only explicit aircraft manifests as aircraft
        return False
    # no manifest type: look for an Airplanes/Rotorcraft SimObjects folder
    for p in package.rglob("SimObjects"):
        if p.is_dir():
            for sub in p.iterdir():
                if sub.name.lower() in ("airplanes", "rotorcraft"):
                    return True
    return False

# Legacy FourCC -> texconv (DXGI) format name
FOURCC_TO_TEXCONV = {
    "DXT1": "BC1_UNORM",
    "DXT3": "BC2_UNORM",
    "DXT5": "BC3_UNORM",
    "ATI1": "BC4_UNORM",
    "BC4U": "BC4_UNORM",
    "BC4S": "BC4_SNORM",
    "ATI2": "BC5_UNORM",
    "BC5U": "BC5_UNORM",
    "BC5S": "BC5_SNORM",
    "BC4US": "BC4_UNORM",  # not standard, harmless
}

# DX10 header dxgiFormat -> texconv format name (only what we expect to meet)
DXGI_TO_TEXCONV = {
    2: "R32G32B32A32_FLOAT",
    10: "R16G16B16A16_FLOAT",
    28: "R8G8B8A8_UNORM",
    29: "R8G8B8A8_UNORM_SRGB",
    31: "R8G8B8A8_SNORM",
    49: "R8G8_UNORM",
    54: "R16_FLOAT",
    56: "R16_UNORM",
    61: "R8_UNORM",
    71: "BC1_UNORM",
    72: "BC1_UNORM_SRGB",
    74: "BC2_UNORM",
    75: "BC2_UNORM_SRGB",
    77: "BC3_UNORM",
    78: "BC3_UNORM_SRGB",
    80: "BC4_UNORM",
    81: "BC4_SNORM",
    83: "BC5_UNORM",
    84: "BC5_SNORM",
    87: "B8G8R8A8_UNORM",
    88: "B8G8R8X8_UNORM",
    91: "B8G8R8A8_UNORM_SRGB",
    95: "BC6H_UF16",
    96: "BC6H_SF16",
    98: "BC7_UNORM",
    99: "BC7_UNORM_SRGB",
}

# texconv output formats that are legal block-compressed targets and the
# number of bytes per 4x4 block (or per pixel for uncompressed formats)
BPB = {
    "BC1_UNORM": 8, "BC1_UNORM_SRGB": 8,
    "BC2_UNORM": 16, "BC2_UNORM_SRGB": 16,
    "BC3_UNORM": 16, "BC3_UNORM_SRGB": 16,
    "BC4_UNORM": 8, "BC4_SNORM": 8,
    "BC5_UNORM": 16, "BC5_SNORM": 16,
    "BC6H_UF16": 16, "BC6H_SF16": 16,
    "BC7_UNORM": 16, "BC7_UNORM_SRGB": 16,
}
BPP = {
    "R8G8B8A8_UNORM": 4, "R8G8B8A8_UNORM_SRGB": 4, "R8G8B8A8_SNORM": 4,
    "B8G8R8A8_UNORM": 4, "B8G8R8A8_UNORM_SRGB": 4, "B8G8R8X8_UNORM": 4,
    "R8G8_UNORM": 2, "R8_UNORM": 1,
    "R16_FLOAT": 2, "R16_UNORM": 2,
    "R16G16B16A16_FLOAT": 8, "R32G32B32A32_FLOAT": 16,
}
BLOCK_FORMATS = set(BPB)

FILETIME_EPOCH_DIFF = 11644473600  # seconds between 1601 and 1970


# --------------------------------------------------------------------------- #
# DDS header parsing
# --------------------------------------------------------------------------- #

@dataclass
class DdsInfo:
    w: int
    h: int
    mips: int
    fourcc: str          # 'DXT1' etc, or 'DX10'
    dxgi: Optional[int]  # dxgiFormat when fourcc == 'DX10'
    depth: int
    texconv_fmt: Optional[str]
    size: int


class DdsError(Exception):
    pass


def parse_dds(path: Path) -> DdsInfo:
    with open(path, "rb") as fh:
        head = fh.read(148)
    if len(head) < 128 or head[0:4] != b"DDS ":
        raise DdsError("not a DDS file")
    (size, flags, height, width, pitch, depth, mipcount) = struct.unpack_from("<7I", head, 4)
    if width == 0 or height == 0:
        raise DdsError("invalid dimensions in header")
    # DDS_PIXELFORMAT starts at 76: dwSize@76, dwFlags@80, dwFourCC@84, dwRGBBitCount@88, masks@92..107
    pf_flags, fourcc_raw, rgbbits, rmask, gmask, bmask, amask = struct.unpack_from("<I4s5I", head, 80)
    fourcc = fourcc_raw.decode("latin-1").rstrip("\x00")
    dxgi = None
    if fourcc == "DX10" and len(head) >= 148:
        dxgi = struct.unpack_from("<I", head, 128)[0]
        texconv_fmt = DXGI_TO_TEXCONV.get(dxgi)
    else:
        texconv_fmt = FOURCC_TO_TEXCONV.get(fourcc)
        if texconv_fmt is None and fourcc and fourcc.strip("\x00") and not fourcc.isalnum():
            texconv_fmt = None
        if texconv_fmt is None and (pf_flags & 0x4) and rgbbits in (24, 32):
            # uncompressed RGB(A) masks; only handle the usual layouts
            if rgbbits == 32 and rmask == 0xFF and gmask == 0xFF00 and bmask == 0xFF0000:
                texconv_fmt = "B8G8R8A8_UNORM"
            elif rgbbits == 32 and rmask == 0xFF0000 and gmask == 0xFF00 and bmask == 0xFF:
                texconv_fmt = "R8G8B8A8_UNORM"
    mips = mipcount if (flags & 0x20000 and mipcount > 0) else 1
    return DdsInfo(
        w=width, h=height, mips=mips, fourcc=fourcc, dxgi=dxgi,
        depth=max(1, depth), texconv_fmt=texconv_fmt,
        size=path.stat().st_size,
    )


# Formats texconv writes with the short 128-byte header (legacy FourCC).
# Everything else gets a 148-byte header (128 + DX10 extension).
LEGACY_FOURCC_FORMATS = {
    "BC1_UNORM", "BC2_UNORM", "BC3_UNORM", "BC4_UNORM", "BC4_SNORM", "BC5_UNORM", "BC5_SNORM",
}


def header_len_for_fmt(fmt: str) -> int:
    return 128 if fmt in LEGACY_FOURCC_FORMATS else 148


def expected_size(fmt: str, w: int, h: int, mips: int, depth: int = 1,
                  header: Optional[int] = None) -> Optional[int]:
    """Exact bytes a DDS with this format/size/mips should occupy (incl. headers)."""
    if header is None:
        header = header_len_for_fmt(fmt)
    if fmt in BPB:
        bpb = BPB[fmt]
        total = 0
        ww, hh = w, h
        for _ in range(mips):
            total += max(1, (ww + 3) // 4) * max(1, (hh + 3) // 4) * bpb
            ww = max(1, ww // 2)
            hh = max(1, hh // 2)
        return header + total * depth
    if fmt in BPP:
        bpp = BPP[fmt]
        total = 0
        ww, hh = w, h
        for _ in range(mips):
            total += ww * hh * bpp
            ww = max(1, ww // 2)
            hh = max(1, hh // 2)
        return header + total * depth
    return None


# --------------------------------------------------------------------------- #
# Sizing helpers
# --------------------------------------------------------------------------- #

def is_pow2(n: int) -> bool:
    return n > 0 and (n & (n - 1)) == 0


def target_dims(w: int, h: int, cap: Optional[int], scale: Optional[float],
                min_size: int) -> tuple[int, int]:
    """Compute new dimensions. Only ever shrinks (or keeps) the texture."""
    if scale is not None:
        nw = max(min_size, int(round(w * scale)))
        nh = max(min_size, int(round(h * scale)))
        if is_pow2(w) and is_pow2(h):
            # snap to powers of two
            nw = _snap_pow2(nw, min_size)
            nh = _snap_pow2(nh, min_size)
        else:
            nw -= nw % 4
            nh -= nh % 4
            nw, nh = max(4, nw), max(4, nh)
        if nw > w:
            nw = w
        if nh > h:
            nh = h
        return nw, nh

    # cap mode: shrink the longer side until it fits under the cap
    if cap is None:
        return w, h
    if is_pow2(w) and is_pow2(h):
        nw, nh = w, h
        while max(nw, nh) > cap and min(nw, nh) > 1:
            nw //= 2
            nh //= 2
        nw = max(nw, 1)
        nh = max(nh, 1)
        return nw, nh
    # non power-of-two: proportional scale, rounded to the nearest pixel
    longest = max(w, h)
    if longest <= cap:
        return w, h
    f = cap / longest
    nw = min(w, max(4, int(round(w * f))))
    nh = min(h, max(4, int(round(h * f))))
    return nw, nh


def _snap_pow2(n: int, floor: int) -> int:
    p = 1
    while p * 2 <= n:
        p *= 2
    return max(p, floor if is_pow2(floor) else 1)


# --------------------------------------------------------------------------- #
# Package / inventory
# --------------------------------------------------------------------------- #

@dataclass
class Item:
    rel: str                  # relative path with '/' separators (as on disk)
    src: Path
    info: DdsInfo
    kind: str = "dds"         # dds | ktx2
    new_w: int = 0
    new_h: int = 0
    action: str = "keep"      # keep | resize | unsupported | error
    note: str = ""
    new_size: int = 0
    est_size: int = 0


def _rel(p: Path, root: Path) -> str:
    return p.relative_to(root).as_posix()


def discover(package: Path) -> list[Path]:
    found = []
    for dirpath, _dirnames, filenames in os.walk(package):
        for fn in filenames:
            if fn.lower().endswith(TEXTURE_EXTS):
                found.append(Path(dirpath) / fn)
    return sorted(found, key=lambda p: _rel(p, package).lower())


def _texture_meta(f: Path) -> tuple[str, DdsInfo, Optional[ktx2.Ktx2Info]]:
    """Return (kind, DDS-shaped info, Ktx2Info or None). Raises on unreadable/unsupported."""
    if f.name.lower().endswith(".ktx2"):
        k = ktx2.parse_ktx2(f)
        info = DdsInfo(w=k.w, h=k.h, mips=k.levels, fourcc=f"KTX2/vk{k.vk}", dxgi=k.dxgi,
                       depth=k.depth, texconv_fmt=k.texconv_fmt, size=k.size)
        return "ktx2", info, k
    return "dds", parse_dds(f), None


def _estimate_size(kind: str, info: DdsInfo, k, nw: int, nh: int) -> int:
    n_mips = _full_mips(nw, nh) if info.mips > 1 else 1
    if kind == "ktx2":
        return ktx2.estimate_size(k, nw, nh, n_mips)
    est = expected_size(info.texconv_fmt, nw, nh, n_mips, info.depth)
    return est if est is not None else 0


def effective_cockpit_cap(cockpit_cap: Optional[int]) -> int:
    """Cockpit/display texture cap for aircraft packages.

    None -> COCKPIT_CAP (2048, the protected default); otherwise the requested
    size, clamped to the 512 px floor.
    """
    if not cockpit_cap:
        return COCKPIT_CAP
    return max(int(cockpit_cap), MIN_CAP)


def build_inventory(package: Path, cap: Optional[int], scale: Optional[float],
                    min_size: int, protect: bool = False,
                    cockpit_cap: Optional[int] = None) -> tuple[list[Item], list[str]]:
    """Inventory textures and plan the resize.

    protect=True marks aircraft packages: cockpit/display textures are handled
    separately, using ``cockpit_cap`` (None -> COCKPIT_CAP = 2048, i.e. only
    maps larger than 2K are reduced; e.g. 1024 also downsizes 2K cockpit maps).

    Actions: 'resize' (to cap), 'cockpit' (cockpit/display texture above the
    cockpit cap -> resized to it, only when protect=True), 'protected'
    (cockpit/display texture already <= cockpit cap, untouched), 'keep'
    (already at/below cap), 'unsupported'.
    """
    ck_cap = effective_cockpit_cap(cockpit_cap)
    ck_floor = max(min_size, MIN_CAP)
    items: list[Item] = []
    problems: list[str] = []
    for f in discover(package):
        rel = _rel(f, package)
        try:
            kind, info, k = _texture_meta(f)
        except Exception as exc:  # noqa: BLE001
            problems.append(f"{rel}: {exc}")
            continue
        it = Item(rel=rel, src=f, info=info, kind=kind)
        if info.texconv_fmt is None:
            it.action = "unsupported"
            it.note = f"format fourcc={info.fourcc!r} dxgi={info.dxgi}"
            items.append(it)
            continue
        if protect and is_cockpit_texture(rel):
            # cockpit / VC / display texture: cap at the cockpit cap (default 2K), never below the floor
            cw, ch = target_dims(info.w, info.h, ck_cap, None, ck_floor)
            if (cw, ch) == (info.w, info.h):
                it.action = "protected"
                it.est_size = info.size
                it.note = f"cockpit/display texture already <= {ck_cap} px (kept)"
            else:
                it.action = "cockpit"
                it.new_w, it.new_h = cw, ch
                it.est_size = _estimate_size(kind, info, k, cw, ch)
                it.note = f"cockpit/display texture capped at {ck_cap} px"
            items.append(it)
            continue
        nw, nh = target_dims(info.w, info.h, cap, scale, min_size)
        it.new_w, it.new_h = nw, nh
        if nw == info.w and nh == info.h:
            it.action = "keep"
            it.est_size = info.size
        else:
            it.action = "resize"
            it.est_size = _estimate_size(kind, info, k, nw, nh)
        items.append(it)
    return items, problems


def resizable(item: Item) -> bool:
    """True when the item will actually be converted (normal resize or cockpit cap)."""
    return item.action in ("resize", "cockpit")


def _full_mips(w: int, h: int) -> int:
    n = 1
    while w > 1 or h > 1:
        w = max(1, w // 2)
        h = max(1, h // 2)
        n += 1
    return n


# --------------------------------------------------------------------------- #
# Inspect
# --------------------------------------------------------------------------- #

def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:,.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return f"{n:.1f} TB"


def cmd_inspect(args) -> int:
    package = Path(args.package).resolve()
    if not package.is_dir():
        print(f"error: package folder not found: {package}", file=sys.stderr)
        return 2
    print(f"Package : {package}")
    manifest = package / "manifest.json"
    if manifest.exists():
        try:
            m = json.loads(manifest.read_text(encoding="utf-8-sig"))
            print(f"Title   : {m.get('title')}  |  creator: {m.get('creator')}  |  version: {m.get('package_version')}")
        except Exception as exc:  # noqa: BLE001
            print(f"manifest.json unreadable: {exc}")
    layout = package / "layout.json"
    if layout.exists():
        try:
            entries = json.loads(layout.read_text(encoding="utf-8-sig")).get("content", [])
            print(f"layout.json: {len(entries)} entries")
        except Exception as exc:  # noqa: BLE001
            print(f"layout.json unreadable: {exc}")

    protect = (not args.no_protect) and is_aircraft_package(package)
    ck_cap = effective_cockpit_cap(getattr(args, "cockpit_cap", None))
    items, problems = build_inventory(package, args.cap, args.scale, args.min_size, protect=protect,
                                      cockpit_cap=getattr(args, "cockpit_cap", None))
    dds_total = sum(i.info.size for i in items)
    all_files = [p for p in package.rglob("*") if p.is_file()]
    pkg_total = sum(p.stat().st_size for p in all_files)
    print(f"Files   : {len(all_files)} total, {human(pkg_total)}")
    n_ktx = sum(1 for i in items if i.kind == "ktx2")
    print(f"Textures: {len(items)} files ({len(items) - n_ktx} dds, {n_ktx} ktx2), {human(dds_total)} "
          f"({dds_total / pkg_total * 100:.1f}% of package)" if pkg_total else "")

    # breakdown by kind + resolution + format
    groups: dict[tuple[str, int, int, str], list[Item]] = {}
    for it in items:
        groups.setdefault((it.kind, it.info.w, it.info.h, it.info.texconv_fmt or it.info.fourcc), []).append(it)
    print("\nKind  Resolution  Format            Count   Size")
    print("-" * 56)
    for (kind, w, h, fmt), g in sorted(groups.items(), key=lambda kv: (-kv[0][1], -kv[0][2], kv[0][3], kv[0][0])):
        name = f"{w}x{h}"
        if len(name) < 12:
            name = name.ljust(12)
        print(f"{kind:<4}  {name}  {fmt:<16}  {len(g):>5}  {human(sum(i.info.size for i in g)):>10}")

    # breakdown by directory
    dirs: dict[str, list[Item]] = {}
    for it in items:
        dirs.setdefault(str(Path(it.rel).parent.as_posix()), []).append(it)
    print("\nDirectory (top 12 by size):")
    for d, g in sorted(dirs.items(), key=lambda kv: -sum(i.info.size for i in kv[1]))[:12]:
        mx = max(i.info.w for i in g)
        print(f"  {human(sum(i.info.size for i in g)):>10}  {len(g):>4} tex  max {mx}px  {d}")

    # plan
    resize = [i for i in items if i.action in ("resize", "cockpit")]
    new_dds = sum((i.est_size if i.action in ("resize", "cockpit") else i.info.size) for i in items)
    print(f"\nPlan (cap={args.cap}, scale={args.scale}, min={args.min_size}, aircraft protection={'on' if protect else 'off'}"
          + (f", cockpit cap={ck_cap}" if protect else "") + "):")
    print(f"  resize : {len(resize)} files")
    print(f"  keep   : {sum(1 for i in items if i.action == 'keep')} files")
    prot = [i for i in items if i.action == "protected"]
    cock = [i for i in items if i.action == "cockpit"]
    if protect:
        print(f"  cockpit: {len(cock)} cockpit/display textures capped at {ck_cap} px, "
              f"{len(prot)} <= {ck_cap} px (kept untouched)")
    unsup = [i for i in items if i.action == "unsupported"]
    if unsup:
        print(f"  unsupported format: {len(unsup)} files")
        for i in unsup[:10]:
            print(f"      {i.rel}  ({i.note})")
    print(f"  texture size: {human(dds_total)} -> {human(new_dds)} "
          f"(saves {human(dds_total - new_dds)}, {100 * (1 - new_dds / max(dds_total, 1)):.0f}%)")
    print(f"  package : {human(pkg_total)} -> ~{human(pkg_total - dds_total + new_dds)}")
    if problems:
        print("\nProblems:")
        for p in problems[:20]:
            print("  " + p)
    return 0


# --------------------------------------------------------------------------- #
# Optimize
# --------------------------------------------------------------------------- #

def _filetime(p: Path) -> int:
    return int((p.stat().st_mtime + FILETIME_EPOCH_DIFF) * 10_000_000)


PIL_FILTERS = ("LANCZOS", "BICUBIC", "BILINEAR", "BOX", "HAMMING", "NEAREST")
AUTO_FILTER = "AUTO"                       # resolved per texture by choose_filter()
FILTER_CHOICES = (AUTO_FILTER,) + PIL_FILTERS
CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def _pil_filter(name: str):
    from PIL import Image

    resampling = getattr(Image, "Resampling", Image)  # Pillow < 9.1 fallback
    return getattr(resampling, name)


def _exact_pot_downscale(src: int, dst: int) -> bool:
    """True when dst = src / 2^k for an integer k >= 0 (2048->1024, 4096->1024, ...)."""
    if dst <= 0 or src < dst or src % dst:
        return False
    r = src // dst
    return r >= 1 and (r & (r - 1)) == 0


def choose_filter(filter_name: str, src_w: int, src_h: int, dst_w: int, dst_h: int) -> str:
    """Resolve AUTO to a concrete Pillow filter for one texture resize.

    AUTO picks
      * LANCZOS - the target is an exact power-of-two downscale (2K->1K,
        4K->1K, 8K->1K, ...): sharpest result, no aliasing on exact ratios;
      * BOX     - fractional / non-power-of-two ratios (e.g. 1800x256 -> 1024x146):
        area average, no ringing on odd ratios.
    An explicit filter name is returned unchanged.
    """
    name = (filter_name or "LANCZOS").upper()
    if name != AUTO_FILTER:
        return name
    if _exact_pot_downscale(src_w, dst_w) and _exact_pot_downscale(src_h, dst_h):
        return "LANCZOS"
    return "BOX"


def _run(cmd: list[str], what: str) -> None:
    # CREATE_NO_WINDOW: texconv must never flash a console window (pythonw / .exe)
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          text=True, errors="replace", timeout=600,
                          creationflags=CREATE_NO_WINDOW)
    if proc.returncode != 0:
        raise RuntimeError(f"{what} failed ({proc.returncode}): {proc.stdout.strip()[-600:]}")


def _texconv_decode_to_png(texconv: Path, src: Path, out_dir: Path) -> Path:
    """DDS -> straight-alpha RGBA PNG at the same resolution (no resizing here)."""
    _run([str(texconv), "-nologo", "-y", "-ft", "png", "-f", "R8G8B8A8_UNORM",
          "-o", str(out_dir), str(src)], "texconv decode")
    pngs = [p for p in out_dir.iterdir() if p.is_file() and p.suffix.lower() == ".png"]
    if len(pngs) != 1:
        raise RuntimeError(f"expected 1 decoded PNG, got {len(pngs)}")
    return pngs[0]


def _texconv_encode_from_png(texconv: Path, png: Path, out_dir: Path, fmt: str,
                             mips: int) -> Path:
    """PNG -> DDS in the target format, generating mips (mips=0) or a single mip (1)."""
    _run([str(texconv), "-nologo", "-y", "-ft", "dds", "-f", fmt, "-m", str(mips),
          "-o", str(out_dir), str(png)], "texconv encode")
    dds = [p for p in out_dir.iterdir() if p.is_file() and p.suffix.lower() == ".dds"]
    if len(dds) != 1:
        raise RuntimeError(f"expected 1 encoded DDS, got {len(dds)}")
    return dds[0]


def _resize_straight_alpha(im, size: tuple[int, int], flt: str):
    """Resize every channel independently.

    Pillow (>= 9.2) and texconv both premultiply alpha when resizing RGBA, which
    zeroes the RGB of fully transparent texels (white decal backgrounds turn
    black) and creates dark fringes around transparent edges. MSFS textures are
    straight (non-premultiplied) alpha, so each channel is filtered on its own.
    """
    from PIL import Image

    if im.mode != "RGBA":
        im = im.convert("RGBA")
    chans = [c.resize(size, _pil_filter(flt)) for c in im.split()]
    return Image.merge("RGBA", chans)


def _convert_ktx2(item: Item, args, out_pkg: Path, texconv: Path) -> Item:
    """Convert one KTX2 texture: extract top mip -> temp DDS -> decode/PNG ->
    channel-wise resize -> texconv encode -> rebuild the KTX2 container."""
    scratch = Path(tempfile.mkdtemp(prefix="msfsopt_"))
    try:
        from PIL import Image

        k = ktx2.parse_ktx2(item.src)
        want_mips = 0 if k.levels > 1 else 1
        in_dir, dec_dir, enc_dir = scratch / "in", scratch / "dec", scratch / "enc"
        for d in (in_dir, dec_dir, enc_dir):
            d.mkdir()
        # top mip of the original, wrapped in a temporary DX10 DDS for texconv
        top = ktx2.top_mip(item.src, k)
        (in_dir / "in.dds").write_bytes(ktx2.wrap_top_as_dds(k, top))

        # 1. decode to straight-alpha RGBA PNG
        png = _texconv_decode_to_png(texconv, in_dir / "in.dds", dec_dir)
        # 2. resize channels independently (AUTO resolves per texture)
        flt = choose_filter(args.filter, item.info.w, item.info.h, item.new_w, item.new_h)
        with Image.open(png) as im:
            im.load()
            resized = _resize_straight_alpha(im, (item.new_w, item.new_h), flt)
        resized_png = enc_dir / "resized.png"
        resized.save(resized_png, compress_level=1)
        # 3. encode to the matching BCn format, regenerating the mip chain
        dds = _texconv_encode_from_png(texconv, resized_png, enc_dir, k.texconv_fmt, want_mips)
        dds_info = parse_dds(dds)
        if (dds_info.w, dds_info.h) != (item.new_w, item.new_h):
            raise RuntimeError(f"texconv output {dds_info.w}x{dds_info.h} != {item.new_w}x{item.new_h}")
        if dds_info.texconv_fmt != k.texconv_fmt:
            raise RuntimeError(f"format mismatch after encode: {dds_info.texconv_fmt} != {k.texconv_fmt}")
        raw = dds.read_bytes()
        pos = 148 if dds_info.fourcc == "DX10" else 128
        mips: list[bytes] = []
        dims = ktx2.mip_dims(item.new_w, item.new_h, dds_info.mips)
        for mw, mh in dims:
            sz = ktx2.mip_size(k.texconv_fmt, mw, mh)
            mips.append(raw[pos:pos + sz])
            pos += sz
        if pos != len(raw) or any(len(m) != ktx2.mip_size(k.texconv_fmt, mw, mh) for m, (mw, mh) in zip(mips, dims)):
            raise RuntimeError("unexpected texconv DDS layout while splitting mips")

        # 4. rebuild the KTX2 container with the original vkFormat, DFD and KVD
        data = ktx2.build_ktx2(k, item.new_w, item.new_h, mips)
        dst = out_pkg / item.rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.exists():
            try:
                dst.unlink()
            except OSError:
                os.chmod(dst, 0o666)
                dst.unlink()
        dst.write_bytes(data)

        # 5. validate what was written
        nk = ktx2.parse_ktx2(dst)
        if (nk.w, nk.h, nk.levels, nk.vk) != (item.new_w, item.new_h, len(mips), k.vk):
            raise RuntimeError("rebuilt KTX2 header mismatch")
        if nk.dfd != k.dfd or nk.kvd != k.kvd:
            raise RuntimeError("rebuilt KTX2 DFD/KVD mismatch")
        if nk.level_offsets[0] + nk.level_lengths[0] != len(data):
            raise RuntimeError("rebuilt KTX2 has unexpected trailing bytes")
        item.new_size = len(data)
        item.action = "resized"
        item.note = f"{nk.w}x{nk.h} {k.texconv_fmt} vk={k.vk} mips={nk.levels}"
    except Exception as exc:  # noqa: BLE001
        item.action = "failed"
        item.note = str(exc)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    return item


def _convert_one(item: Item, args, out_pkg: Path, texconv: Path) -> Item:
    """Convert a single texture into the out package tree. Runs in a worker thread."""
    if item.kind == "ktx2":
        return _convert_ktx2(item, args, out_pkg, texconv)
    scratch = Path(tempfile.mkdtemp(prefix="msfsopt_"))
    try:
        from PIL import Image

        mips = 0 if item.info.mips > 1 else 1
        # Work on a short, ASCII, lowercase scratch copy: avoids long-path and
        # case issues in texconv and keeps output naming predictable.
        in_dir, dec_dir, enc_dir = scratch / "in", scratch / "dec", scratch / "enc"
        for d in (in_dir, dec_dir, enc_dir):
            d.mkdir()
        work_src = in_dir / "in.dds"
        shutil.copyfile(item.src, work_src)

        # 1. decode original DDS to a straight-alpha RGBA PNG (same resolution)
        png = _texconv_decode_to_png(texconv, work_src, dec_dir)
        # 2. resize every channel independently (straight alpha, no premultiply; AUTO resolves per texture)
        flt = choose_filter(args.filter, item.info.w, item.info.h, item.new_w, item.new_h)
        with Image.open(png) as im:
            im.load()
            resized = _resize_straight_alpha(im, (item.new_w, item.new_h), flt)
        resized_png = enc_dir / "resized.png"
        resized.save(resized_png, compress_level=1)
        # 3. encode back to the original pixel format with a fresh full mip chain
        produced = _texconv_encode_from_png(texconv, resized_png, enc_dir, item.info.texconv_fmt, mips)

        dst = out_pkg / item.rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.exists():
            try:
                dst.unlink()
            except OSError:
                os.chmod(dst, 0o666)
                dst.unlink()
        shutil.move(str(produced), str(dst))
        new_info = parse_dds(dst)
        exp = expected_size(item.info.texconv_fmt, item.new_w, item.new_h,
                            new_info.mips, item.info.depth,
                            header=148 if new_info.fourcc == "DX10" else 128)
        if new_info.w != item.new_w or new_info.h != item.new_h:
            raise RuntimeError(f"dimension mismatch after convert: {new_info.w}x{new_info.h}")
        if new_info.texconv_fmt != item.info.texconv_fmt:
            raise RuntimeError(f"format mismatch after convert: {new_info.texconv_fmt} != {item.info.texconv_fmt}")
        if exp is not None and exp != new_info.size:
            raise RuntimeError(f"unexpected output size {new_info.size}, expected {exp}")
        item.new_size = new_info.size
        item.action = "resized"
        item.note = f"{new_info.w}x{new_info.h} {new_info.texconv_fmt} mips={new_info.mips}"
    except Exception as exc:  # noqa: BLE001
        item.action = "failed"
        item.note = str(exc)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    return item


def _copy_package(src: Path, dst: Path) -> None:
    """Copy the whole package tree.

    Note: MSFS packages from the Store/Marketplace usually carry the Windows EFS
    'Encrypted' attribute. robocopy tries to reproduce that attribute on the
    destination and fails (ERROR 6000), so we use shutil.copy2, which reads the
    files decrypted and writes ordinary files. Timestamps are preserved.
    """
    dst.mkdir(parents=True, exist_ok=True)
    for dirpath, _dirnames, filenames in os.walk(src):
        rel = os.path.relpath(dirpath, src)
        target_dir = dst if rel == "." else dst / rel
        target_dir.mkdir(parents=True, exist_ok=True)
        for fn in filenames:
            s = Path(dirpath) / fn
            d = target_dir / fn
            if d.exists() and d.stat().st_size == s.stat().st_size and \
                    abs(d.stat().st_mtime - s.stat().st_mtime) < 2:
                continue  # already copied (e.g. resuming an in-place backup)
            shutil.copy2(s, d)


def _update_layout(out_pkg: Path, changed: dict[str, Item], dry_run: bool) -> tuple[int, int, list[str]]:
    """Update size/date in layout.json for changed textures. Returns (total, updated, notes)."""
    notes: list[str] = []
    layout_path = out_pkg / "layout.json"
    if not layout_path.exists():
        return 0, 0, ["no layout.json in package"]
    raw = layout_path.read_text(encoding="utf-8-sig")
    data = json.loads(raw)
    entries = data.get("content", [])
    lower = {k.lower(): v for k, v in changed.items()}
    updated = 0
    seen: set[str] = set()
    side_modified: dict[str, int] = {}
    for e in entries:
        p = e.get("path", "")
        key = p.replace("\\", "/").lower()
        it = lower.get(key)
        if it is None:
            continue
        f = out_pkg / p
        if not f.exists():
            notes.append(f"layout entry points to missing file: {p}")
            continue
        seen.add(key)
        e["size"] = f.stat().st_size
        e["date"] = _filetime(f)
        updated += 1
        # keep the sibling <texture>.json sidecar's SourceFileDate in sync.
        # Patch only the number in the raw bytes: re-serialising the JSON would
        # re-print floats (e.g. InvAvgColor) with a different precision and
        # change the file length/bytes.
        side = out_pkg / (p + ".json")
        if side.exists():
            try:
                raw = side.read_bytes()
                new = re.sub(rb'("SourceFileDate"\s*:\s*)\d+',
                             lambda m: m.group(1) + str(e["date"]).encode(), raw, count=1)
                if new != raw:
                    side.write_bytes(new)
                    side_modified[(p + ".json").replace("\\", "/").lower()] = len(new)
            except Exception as exc:  # noqa: BLE001
                notes.append(f"sidecar not updated ({side.name}): {exc}")
    # normally sidecar lengths do not change (18-digit FILETIMEs); if one did,
    # refresh its layout.json entry too so sizes on disk and layout agree
    if side_modified:
        for e in entries:
            k = e.get("path", "").replace("\\", "/").lower()
            if k in side_modified and e.get("size") != side_modified[k]:
                e["size"] = side_modified[k]
                e["date"] = _filetime(out_pkg / e["path"])
    orphans = sorted(set(lower) - seen)
    for o in orphans:
        notes.append(f"texture not listed in layout.json (left untouched there): {o}")
    if updated and not dry_run:
        _write_layout(layout_path, data)
    return len(entries), updated, notes


def _write_layout(path: Path, data: dict) -> None:
    """Write layout.json (4-space indent, UTF-8, '\\n' newlines).

    Some vendors (PMDG) list layout.json *inside* its own content list. Its
    self-entry size must equal the byte length of the file itself, so iterate
    until size and date are a fixed point. Other packages are written as-is.
    """
    entries = data.get("content", [])
    self_entries = [e for e in entries
                    if str(e.get("path", "")).replace("\\", "/").lower() == "layout.json"]
    text = json.dumps(data, indent=4, ensure_ascii=False)
    if not self_entries:
        path.write_bytes(text.encode("utf-8"))
        return
    entry = self_entries[0]
    now_ft = int((time.time() + FILETIME_EPOCH_DIFF) * 10_000_000)  # file mtime right after writing
    for _ in range(20):
        entry["date"] = now_ft
        new_text = json.dumps(data, indent=4, ensure_ascii=False)
        n = len(new_text.encode("utf-8"))
        if entry.get("size") == n and new_text == text:
            break
        entry["size"] = n
        text = new_text
    path.write_bytes(text.encode("utf-8"))


def cmd_optimize(args) -> int:
    package = Path(args.package).resolve()
    if not package.is_dir():
        print(f"error: package folder not found: {package}", file=sys.stderr)
        return 2
    texconv = Path(args.texconv).resolve()
    if not texconv.exists():
        print(f"error: texconv.exe not found at {texconv}", file=sys.stderr)
        return 2
    if args.out:
        out_pkg = Path(args.out).resolve()
        if out_pkg == package:
            print("error: --out must differ from --package (use --in-place to modify the package)", file=sys.stderr)
            return 2
        if out_pkg.exists() and not args.overwrite:
            print(f"error: output exists: {out_pkg}\n       pass --overwrite to replace it", file=sys.stderr)
            return 2
        if package in out_pkg.parents or out_pkg in package.parents:
            print("error: --out must not be inside --package or vice versa", file=sys.stderr)
            return 2
    elif not args.in_place and not args.dry_run:
        print("error: give --out <dir> for a new optimized package, or --in-place", file=sys.stderr)
        return 2

    t0 = time.time()
    protect = (not args.no_protect) and is_aircraft_package(package)
    ck_cap = effective_cockpit_cap(getattr(args, "cockpit_cap", None))
    items, problems = build_inventory(package, args.cap, args.scale, args.min_size, protect=protect,
                                      cockpit_cap=getattr(args, "cockpit_cap", None))
    resize = [i for i in items if i.action in ("resize", "cockpit")]
    unsupported = [i for i in items if i.action == "unsupported"]
    protected = [i for i in items if i.action == "protected"]
    cockpit = [i for i in items if i.action == "cockpit"]
    dds_total = sum(i.info.size for i in items)
    est_total = sum((i.est_size if i.action in ("resize", "cockpit") else i.info.size) for i in items)
    print(f"Package : {package}")
    print(f"Textures: {len(items)}, {human(dds_total)} -> ~{human(est_total)} "
          f"| resize {len(resize) - len(cockpit)}, cockpit->{ck_cap} {len(cockpit)}, "
          f"keep {len(items) - len(resize) - len(unsupported) - len(protected)}, "
          f"protected {len(protected)}, unsupported {len(unsupported)}")
    if protect:
        print(f"  aircraft profile: cockpit/display textures capped at {ck_cap} px "
              f"({len(cockpit)} to resize, {len(protected)} already <= {ck_cap} px kept untouched)")
    for u in unsupported:
        print(f"  skip (unsupported format): {u.rel}  [{u.note}]")
    for p in problems:
        print(f"  skip (unreadable): {p}")
    if args.dry_run:
        for i in resize[:args.list]:
            print(f"  {i.info.w}x{i.info.h} -> {i.new_w}x{i.new_h}  {human(i.info.size)} -> {human(i.est_size)}  {i.rel}")
        if len(resize) > args.list:
            print(f"  ... and {len(resize) - args.list} more")
        print("dry run: nothing written")
        return 0

    # 1. prepare the output package
    if args.in_place:
        out_pkg = package
        if not args.backup:
            print("error: --in-place requires --backup <zip or folder> for safety", file=sys.stderr)
            return 2
        print(f"Backing up original package to {args.backup} ...")
        backup = Path(args.backup).resolve()
        if backup.suffix.lower() == ".zip":
            backup.parent.mkdir(parents=True, exist_ok=True)
            if backup.exists():
                backup.unlink()
            import zipfile
            with zipfile.ZipFile(backup, "w", zipfile.ZIP_STORED) as zf:
                for f in package.rglob("*"):
                    if f.is_file():
                        zf.write(f, f.relative_to(package).as_posix())
        else:
            _copy_package(package, backup)
        print(f"  backup done ({time.time() - t0:.0f}s)")
    else:
        out_pkg = Path(args.out).resolve()
        if out_pkg.exists():
            print(f"Removing previous output {out_pkg} ...")
            shutil.rmtree(out_pkg)
        print(f"Copying package -> {out_pkg} ...")
        _copy_package(package, out_pkg)
    print(f"  package tree ready ({time.time() - t0:.0f}s)")

    # 2. convert
    changed: dict[str, Item] = {}
    failed: list[Item] = []
    done = 0
    total = len(resize)
    with futures.ThreadPoolExecutor(max_workers=max(1, args.jobs)) as pool:
        futs = {pool.submit(_convert_one, it, args, out_pkg, texconv): it for it in resize}
        for fut in futures.as_completed(futs):
            it = fut.result()
            done += 1
            if it.action == "resized":
                changed[it.rel] = it
            else:
                failed.append(it)
            if done % 25 == 0 or done == total:
                pct = done / max(total, 1) * 100
                print(f"  converted {done}/{total} ({pct:.0f}%)  elapsed {time.time() - t0:.0f}s", flush=True)
    if failed:
        print(f"WARNING: {len(failed)} textures failed and were kept as originals:")
        for it in failed[:20]:
            print(f"  {it.rel}: {it.note}")

    # 3. layout.json
    total_e, updated, notes = _update_layout(out_pkg, changed, dry_run=False)
    print(f"layout.json: {updated}/{total_e} entries updated")
    for n in notes[:10]:
        print("  note: " + n)
    if len(notes) > 10:
        print(f"  ... {len(notes) - 10} more notes")

    # 4. report
    old_bytes = sum(i.info.size for i in changed.values())
    new_bytes = sum(i.new_size for i in changed.values())
    after_files = [p for p in out_pkg.rglob("*") if p.is_file()]
    after_total = sum(p.stat().st_size for p in after_files)
    before_total = sum(p.stat().st_size for p in package.rglob("*") if p.is_file())
    report = {
        "package": str(package),
        "output": str(out_pkg),
        "created": _dt.datetime.now().isoformat(timespec="seconds"),
        "settings": {"cap": args.cap, "scale": args.scale, "min_size": args.min_size,
                     "filter": args.filter, "cockpit_cap": getattr(args, "cockpit_cap", None)},
        "totals": {
            "dds_files": len(items), "resized": len(changed), "kept": len(items) - len(resize) - len(unsupported),
            "unsupported": len(unsupported), "failed": len(failed),
            "package_bytes_before": before_total, "package_bytes_after": after_total,
            "dds_bytes_before": dds_total, "resized_bytes_before": old_bytes, "resized_bytes_after": new_bytes,
        },
        "files": [asdict(i) | {"src": str(i.src)} for i in items],
    }
    rep_path = Path(args.report).resolve() if args.report else (HERE / "work" / "last-report.json")
    rep_path.parent.mkdir(parents=True, exist_ok=True)
    rep_path.write_text(json.dumps(report, indent=1), encoding="utf-8")
    if args.in_place:
        # the in-place run grew the package temporarily only if backup was a folder inside it; not our case
        pass

    print("\nDone.")
    print(f"  resized textures : {len(changed)}  ({human(old_bytes)} -> {human(new_bytes)}, saved {human(old_bytes - new_bytes)})")
    print(f"  package size     : {human(before_total)} -> {human(after_total)}  (saved {human(before_total - after_total)})")
    print(f"  output           : {out_pkg}")
    print(f"  report           : {rep_path}")
    print(f"  elapsed          : {time.time() - t0:.0f}s")
    return 0 if not failed else 1


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Downscale DDS textures in an MSFS scenery package / add-on.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def add_common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--package", required=True, help="Path to the add-on folder (contains manifest.json)")
        p.add_argument("--cap", type=int, default=None, help="Maximum texture dimension (power of two), e.g. 1024")
        p.add_argument("--scale", type=float, default=None, help="Scale factor instead of --cap, e.g. 0.5")
        p.add_argument("--min-size", type=int, default=MIN_CAP,
                       help=f"Never shrink below this many pixels on the longest side (default {MIN_CAP})")
        p.add_argument("--cockpit-cap", type=int, default=None, metavar="N",
                       help="Aircraft packages: downscale cockpit/display textures to this size as well "
                            f"(e.g. 1024; floor {MIN_CAP} px). Default: keep them at up to {COCKPIT_CAP} px / untouched")
        p.add_argument("--no-protect", action="store_true",
                       help="Aircraft packages: treat cockpit/display textures like any other texture "
                            "(downscale them to --cap; same as --cockpit-cap <cap>)")

    p_ins = sub.add_parser("inspect", help="Inventory textures, show savings estimate")
    add_common(p_ins)
    p_ins.set_defaults(func=cmd_inspect)

    p_opt = sub.add_parser("optimize", help="Build an optimized copy of the package")
    add_common(p_opt)
    p_opt.add_argument("--out", help="Output folder for the optimized package")
    p_opt.add_argument("--overwrite", action="store_true", help="Allow replacing an existing --out folder")
    p_opt.add_argument("--in-place", action="store_true", help="Modify the package in place (needs --backup)")
    p_opt.add_argument("--backup", help="Backup folder or .zip used with --in-place")
    p_opt.add_argument("--filter", default=AUTO_FILTER, choices=list(FILTER_CHOICES),
                       help="Resampling filter used for the downscale. AUTO (default): LANCZOS for exact "
                            "power-of-two downscales, BOX (area average) for fractional / non-POT ratios")
    p_opt.add_argument("--jobs", type=int, default=max(1, min(4, (os.cpu_count() or 4) // 2)),
                       help="Parallel texconv processes (default: half the CPU cores, max 4)")
    p_opt.add_argument("--texconv", default=str(DEFAULT_TEXCONV), help="Path to texconv.exe")
    p_opt.add_argument("--report", help="Where to write the JSON report (default work/last-report.json)")
    p_opt.add_argument("--dry-run", action="store_true", help="Only show what would be converted")
    p_opt.add_argument("--list", type=int, default=15, help="With --dry-run: number of files to list")
    p_opt.set_defaults(func=cmd_optimize)

    args = ap.parse_args(argv)
    if args.cap is None and args.scale is None:
        # sensible default for inspect/optimize when nothing given: cap at 1024
        args.cap = 1024
    if args.cap is not None and args.scale is not None:
        print("error: use either --cap or --scale, not both", file=sys.stderr)
        return 2
    if args.cap is not None and args.cap < MIN_CAP:
        print(f"error: --cap {args.cap} is below the {MIN_CAP} px floor (textures are never shrunk below {MIN_CAP} px)",
              file=sys.stderr)
        return 2
    if args.min_size < MIN_CAP:
        args.min_size = MIN_CAP
    ck = getattr(args, "cockpit_cap", None)
    if ck is not None and ck < MIN_CAP:
        print(f"error: --cockpit-cap {ck} is below the {MIN_CAP} px floor (textures are never shrunk below {MIN_CAP} px)",
              file=sys.stderr)
        return 2
    if ck is not None and args.no_protect:
        print("error: use either --cockpit-cap or --no-protect, not both", file=sys.stderr)
        return 2
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
