"""BCn block decoders used for verification (numpy + texture2ddecoder).

All decoders return float32 arrays shaped (h, w, C) in the 0..255 domain.
BC5_SNORM is decoded here because texture2ddecoder only implements unsigned BC5.
"""
from __future__ import annotations

import numpy as np

try:
    import texture2ddecoder as t2d
except Exception:  # pragma: no cover - optional dependency at import time
    t2d = None

# bytes per 4x4 block
BLOCK_BYTES = {
    "BC1_UNORM": 8, "BC1_UNORM_SRGB": 8, "BC2_UNORM": 16, "BC2_UNORM_SRGB": 16,
    "BC3_UNORM": 16, "BC3_UNORM_SRGB": 16, "BC4_UNORM": 8, "BC4_SNORM": 8,
    "BC5_UNORM": 16, "BC5_SNORM": 16, "BC6H_UF16": 16, "BC6H_SF16": 16,
    "BC7_UNORM": 16, "BC7_UNORM_SRGB": 16,
}
# bytes per pixel for uncompressed formats
PIXEL_BYTES = {
    "R8G8B8A8_UNORM": 4, "R8G8B8A8_UNORM_SRGB": 4, "R8G8B8A8_SNORM": 4,
    "B8G8R8A8_UNORM": 4, "B8G8R8A8_UNORM_SRGB": 4, "B8G8R8X8_UNORM": 4,
    "R8G8_UNORM": 2, "R8_UNORM": 1, "R16_FLOAT": 2, "R16_UNORM": 2,
    "R16G16B16A16_FLOAT": 8, "R32G32B32A32_FLOAT": 16,
}


def _unsigned_decoders():
    if t2d is None:
        return {}
    return {
        "BC1_UNORM": (t2d.decode_bc1, 8), "BC1_UNORM_SRGB": (t2d.decode_bc1, 8),
        "BC3_UNORM": (t2d.decode_bc3, 16), "BC3_UNORM_SRGB": (t2d.decode_bc3, 16),
        "BC4_UNORM": (t2d.decode_bc4, 8),
        "BC5_UNORM": (t2d.decode_bc5, 16),
        "BC7_UNORM": (t2d.decode_bc7, 16), "BC7_UNORM_SRGB": (t2d.decode_bc7, 16),
    }


UNSIGNED = _unsigned_decoders()
SNORM = {"BC5_SNORM": 16, "BC4_SNORM": 8}


def is_supported(fmt: str) -> bool:
    return fmt in UNSIGNED or fmt in SNORM


def mip_size(fmt: str, w: int, h: int) -> int:
    """Byte size of one mip level of this format."""
    if fmt in BLOCK_BYTES:
        return max(1, (w + 3) // 4) * max(1, (h + 3) // 4) * BLOCK_BYTES[fmt]
    return w * h * PIXEL_BYTES.get(fmt, 4)


def decode_snorm(data: bytes, w: int, h: int, nch: int) -> np.ndarray:
    """SNORM block format (BC5_SNORM: nch=2, BC4_SNORM: nch=1) -> 0..255 domain."""
    bpb = 8 if nch == 1 else 16
    bw, bh = max(1, (w + 3) // 4), max(1, (h + 3) // 4)
    blk = np.frombuffer(data, dtype=np.uint8, count=bw * bh * bpb).reshape(bh, bw, bpb)
    out = np.zeros((bh * 4, bw * 4, nch), dtype=np.float32)
    for ch in range(nch):
        off = ch * 8
        e0 = blk[..., off].view(np.int8).astype(np.float32) / 127.0
        e1 = blk[..., off + 1].view(np.int8).astype(np.float32) / 127.0
        bits = np.zeros((bh, bw), dtype=np.uint64)
        for i in range(6):
            bits |= blk[..., off + 2 + i].astype(np.uint64) << np.uint64(8 * i)
        pal = np.zeros((8, bh, bw), dtype=np.float32)
        pal[0], pal[1] = e0, e1
        big = e0 > e1
        for k in range(2, 8):
            interp_big = ((8 - k) * e0 + (k - 1) * e1) / 7.0
            if k <= 5:
                interp_small = ((6 - k) * e0 + (k - 1) * e1) / 5.0
            else:
                interp_small = np.float32(-1.0 if k == 6 else 1.0)
            pal[k] = np.where(big, interp_big, interp_small)
        for p in range(16):
            idx = ((bits >> np.uint64(3 * p)) & np.uint64(7)).astype(np.int64)
            val = np.take_along_axis(pal, idx[None, ...], axis=0)[0]
            r, c = divmod(p, 4)
            out[r::4, c::4, ch] = val
    out = out[:h, :w, :] * 127.5 + 127.5
    return out.astype(np.float32)


def decode(data: bytes, fmt: str, w: int, h: int) -> np.ndarray:
    """Decode raw block data of the top mip to (h, w, C) float32 in 0..255."""
    if fmt in SNORM:
        return decode_snorm(data, w, h, 2 if fmt == "BC5_SNORM" else 1)
    if fmt not in UNSIGNED:
        raise ValueError(f"no decoder for {fmt}")
    fn = UNSIGNED[fmt][0]
    raw = fn(data, w, h)
    arr = np.frombuffer(raw, dtype=np.uint8)
    c = arr.size // (w * h)
    return arr.reshape(h, w, c).astype(np.float32)
