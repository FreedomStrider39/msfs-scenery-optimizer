"""Minimal MSFS 2024 KTX2 texture container support (stdlib only).

MSFS 2024 packages ship textures as KTX 2.0 files written by "ASOBO_FlightSim":
  * plain (uncompressed) KTX2, i.e. supercompressionScheme == 0
  * vkFormat = a BCn block format (BC1/BC3/BC4/BC5/BC6H/BC7) or RGBA8
  * full mip chain stored smallest level first, level data aligned to block size
  * A DFD (data format descriptor) and KVD (ASOBO_flags, ASOBO_opacities,
    ASOBO_transp, ASOBOtexversion, KTXwriter) copied verbatim when rebuilding

To re-encode with texconv we extract the top mip into a temporary DX10 DDS,
decode/resize/encode with the same pipeline as DDS textures, then rebuild the
KTX2 container around the newly encoded mip chain (same vkFormat, DFD and KVD,
new dimensions and level index).
"""
from __future__ import annotations

import struct
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

KTX2_IDENT = bytes.fromhex("AB4B5458203230BB0D0A1A0A")

# vkFormat -> (texconv format name, DXGI format)
VK_FORMATS: dict[int, tuple[str, int]] = {
    28: ("R8G8B8A8_UNORM", 28), 29: ("R8G8B8A8_UNORM_SRGB", 29), 31: ("R8G8B8A8_SNORM", 31),
    37: ("R8G8B8A8_UNORM", 28), 43: ("R8G8B8A8_UNORM_SRGB", 29),
    131: ("BC1_UNORM", 71), 132: ("BC1_UNORM_SRGB", 72),
    133: ("BC1_UNORM", 71), 134: ("BC1_UNORM_SRGB", 72),
    135: ("BC2_UNORM", 74), 136: ("BC2_UNORM_SRGB", 75),
    137: ("BC3_UNORM", 77), 138: ("BC3_UNORM_SRGB", 78),
    139: ("BC4_UNORM", 80), 140: ("BC4_SNORM", 81),
    141: ("BC5_UNORM", 83), 142: ("BC5_SNORM", 84),
    143: ("BC6H_UF16", 95), 144: ("BC6H_SF16", 96),
    145: ("BC7_UNORM", 98), 146: ("BC7_UNORM_SRGB", 99),
}

BLOCK_BYTES = {
    "BC1_UNORM": 8, "BC1_UNORM_SRGB": 8, "BC2_UNORM": 16, "BC2_UNORM_SRGB": 16,
    "BC3_UNORM": 16, "BC3_UNORM_SRGB": 16, "BC4_UNORM": 8, "BC4_SNORM": 8,
    "BC5_UNORM": 16, "BC5_SNORM": 16, "BC6H_UF16": 16, "BC6H_SF16": 16,
    "BC7_UNORM": 16, "BC7_UNORM_SRGB": 16,
}
PIXEL_BYTES = {
    "R8G8B8A8_UNORM": 4, "R8G8B8A8_UNORM_SRGB": 4, "R8G8B8A8_SNORM": 4,
}


class Ktx2Error(Exception):
    pass


def mip_size(fmt: str, w: int, h: int) -> int:
    if fmt in BLOCK_BYTES:
        return max(1, (w + 3) // 4) * max(1, (h + 3) // 4) * BLOCK_BYTES[fmt]
    return w * h * PIXEL_BYTES[fmt]


def mip_dims(w: int, h: int, levels: int) -> list[tuple[int, int]]:
    return [(max(1, w >> i), max(1, h >> i)) for i in range(levels)]


def alignment_of(fmt: str) -> int:
    """Level data alignment: the texel block size (8 or 16) / 4 for RGBA8."""
    return BLOCK_BYTES.get(fmt, PIXEL_BYTES.get(fmt, 4))


@dataclass
class Ktx2Info:
    vk: int
    texconv_fmt: str
    dxgi: int
    w: int
    h: int
    depth: int
    layers: int
    faces: int
    levels: int
    supercomp: int
    type_size: int
    size: int
    dfd: bytes
    kvd: bytes
    level_offsets: list[int]
    level_lengths: list[int]
    level_uncompressed: list[int]

    @property
    def mips(self) -> int:
        """Alias for levels (the interface verify.py expects from DDS info)."""
        return self.levels

    @property
    def alignment(self) -> int:
        return alignment_of(self.texconv_fmt)

    @property
    def bpb(self) -> int:
        return BLOCK_BYTES.get(self.texconv_fmt, PIXEL_BYTES.get(self.texconv_fmt, 4))


def parse_ktx2(path: Path | str) -> Ktx2Info:
    path = Path(path)
    size = path.stat().st_size
    with open(path, "rb") as fh:
        head = fh.read(80)
        if len(head) < 80 or head[:12] != KTX2_IDENT:
            raise Ktx2Error("not a KTX 2.0 file")
        vk, type_size, w, h, d, layers, faces, levels, sc = struct.unpack_from("<9I", head, 12)
        dfd_off, dfd_len, kvd_off, kvd_len = struct.unpack_from("<4I", head, 48)
        sgd_off, sgd_len = struct.unpack_from("<2Q", head, 64)
        if sc != 0:
            raise Ktx2Error(f"supercompression scheme {sc} is not supported (only plain KTX2)")
        if sgd_len:
            raise Ktx2Error("supercompression global data present")
        if vk not in VK_FORMATS:
            raise Ktx2Error(f"unsupported vkFormat {vk}")
        if faces != 1 or layers not in (0, 1) or d not in (0, 1):
            raise Ktx2Error(f"unsupported layout (faces={faces}, layers={layers}, depth={d})")
        if levels < 1:
            raise Ktx2Error("levelCount is 0 (runtime mip generation is not supported)")
        fmt, dxgi = VK_FORMATS[vk]
        idx = fh.read(24 * levels)
        if len(idx) < 24 * levels:
            raise Ktx2Error("truncated level index")
        offs, lens, uncs = [], [], []
        for i in range(levels):
            off, ln, un = struct.unpack_from("<3Q", idx, 24 * i)
            offs.append(off)
            lens.append(ln)
            uncs.append(un)
        fh.seek(dfd_off)
        dfd = fh.read(dfd_len)
        kvd = b""
        if kvd_len:
            fh.seek(kvd_off)
            kvd = fh.read(kvd_len)
    info = Ktx2Info(vk=vk, texconv_fmt=fmt, dxgi=dxgi, w=w, h=h, depth=d, layers=layers, faces=faces,
                    levels=levels, supercomp=sc, type_size=type_size, size=size, dfd=dfd, kvd=kvd,
                    level_offsets=offs, level_lengths=lens, level_uncompressed=uncs)
    # structural sanity checks
    dims = mip_dims(w, h, levels)
    for i, (mw, mh) in enumerate(dims):
        exp = mip_size(fmt, mw, mh)
        if lens[i] != exp or uncs[i] != exp:
            raise Ktx2Error(f"level {i} size {lens[i]} != expected {exp} (or uncompressed differs)")
        if offs[i] + lens[i] > size:
            raise Ktx2Error(f"level {i} exceeds file size")
        # KTX2 asks for block-size alignment (8/16 bytes), but some third-party
        # packs (e.g. the SWISS A220 livery fleet) only align levels to 4 bytes
        # and the sim loads them fine: accept 4-byte alignment on read. Rebuilt
        # files are written fully aligned (see _layout).
        if offs[i] % info.alignment and offs[i] % min(info.alignment, 4):
            raise Ktx2Error(f"level {i} offset {offs[i]} is not aligned to {info.alignment} or 4 bytes")
    return info


def top_mip(path: Path | str, info: Ktx2Info) -> bytes:
    with open(path, "rb") as fh:
        fh.seek(info.level_offsets[0])
        data = fh.read(info.level_lengths[0])
    if len(data) != info.level_lengths[0]:
        raise Ktx2Error("truncated top mip")
    return data


def wrap_top_as_dds(info: Ktx2Info, data: bytes, w: Optional[int] = None,
                    h: Optional[int] = None) -> bytes:
    """Build a 148-byte DX10 DDS around one level of raw blocks (for texconv)."""
    w = info.w if w is None else w
    h = info.h if h is None else h
    if len(data) != mip_size(info.texconv_fmt, w, h):
        raise Ktx2Error("data length does not match top level size")
    is_block = info.texconv_fmt in BLOCK_BYTES
    pitch = len(data) if is_block else w * PIXEL_BYTES[info.texconv_fmt]
    out = bytearray()
    out += b"DDS " + struct.pack("<7I", 124, 0x1 | 0x2 | 0x4 | 0x1000 | 0x80000, h, w, pitch, 1, 1)
    out += b"\x00" * 44
    out += struct.pack("<II4s5I", 32, 0x4, b"DX10", 0, 0, 0, 0, 0)
    out += struct.pack("<5I", 0x1000, 0, 0, 0, 0)
    out += struct.pack("<5I", info.dxgi, 3, 0, 1, 0)
    assert len(out) == 148
    return bytes(out) + data


def _layout(info: Ktx2Info, nw: int, nh: int, nlevels: int) -> tuple[list[int], list[int], int]:
    """Compute level offsets/lengths for a rebuilt KTX2 (smallest level first)."""
    dims = mip_dims(nw, nh, nlevels)
    lens = [mip_size(info.texconv_fmt, mw, mh) for mw, mh in dims]
    align = info.alignment
    pos = 80 + 24 * nlevels + len(info.dfd) + len(info.kvd)
    pos = (pos + align - 1) // align * align
    offs = [0] * nlevels
    for i in range(nlevels - 1, -1, -1):  # stored smallest (last level) first
        pos = (pos + align - 1) // align * align
        offs[i] = pos
        pos += lens[i]
    return offs, lens, pos


def estimate_size(info: Ktx2Info, nw: int, nh: int, nlevels: int) -> int:
    return _layout(info, nw, nh, nlevels)[2]


def build_ktx2(info: Ktx2Info, nw: int, nh: int, mips: list[bytes],
               dfd: Optional[bytes] = None, kvd: Optional[bytes] = None) -> bytes:
    """Rebuild a KTX2 with the same vkFormat/DFD/KVD and a new mip chain.

    mips[0] is level 0 (nw x nh), mips[-1] the smallest level.
    """
    dfd = info.dfd if dfd is None else dfd
    kvd = info.kvd if kvd is None else kvd
    n = len(mips)
    for i, (mw, mh) in enumerate(mip_dims(nw, nh, n)):
        exp = mip_size(info.texconv_fmt, mw, mh)
        if len(mips[i]) != exp:
            raise Ktx2Error(f"mip {i} has {len(mips[i])} bytes, expected {exp} ({mw}x{mh})")
    offs, lens, total = _layout(info, nw, nh, n)
    out = bytearray(total)
    out[0:12] = KTX2_IDENT
    struct.pack_into("<9I", out, 12, info.vk, info.type_size, nw, nh, info.depth, info.layers, 1, n, 0)
    for i in range(n):
        struct.pack_into("<3Q", out, 80 + 24 * i, offs[i], lens[i], lens[i])
    d0 = 80 + 24 * n
    k0 = d0 + len(dfd)
    struct.pack_into("<4I", out, 48, d0, len(dfd), k0, len(kvd))
    # supercompression global data: offset/length remain 0
    out[d0:d0 + len(dfd)] = dfd
    out[k0:k0 + len(kvd)] = kvd
    for i in range(n):
        out[offs[i]:offs[i] + lens[i]] = mips[i]
    return bytes(out)
