#!/usr/bin/env python3
"""
verify.py - validate an optimized MSFS package against its original.

Handles both legacy DDS textures and MSFS 2024 KTX2 textures.

Checks
------
1. File tree: identical set of files; only textures, layout.json and the
   texture sidecars (*.dds.json / *.ktx2.json) may differ. Every other file
   (bgl, cgl, gltf, bin, cfg, xml, flags, ...) must be byte-identical.
2. For every resized texture:
     - dimensions are smaller and within the requested cap, aspect kept
     - pixel format / fourCC / KTX2 vkFormat kept, mip count sane
     - DDS: file size equals the theoretical size for the header
       KTX2: level index is consistent, sized exactly, aligned and non-overlapping;
             DFD and KVD metadata identical to the original
     - top mip decodes and resembles the original resampled to the new size
3. layout.json: every entry exists, sizes match disk; resized textures got new
   size+date, all other entries are untouched.
4. Texture sidecar JSONs: unchanged except SourceFileDate for resized textures.

Requires: numpy, pillow, texture2ddecoder   (pip install numpy pillow texture2ddecoder)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sys
from pathlib import Path
from typing import Optional

import numpy as np
from PIL import Image

import bcn
import ktx2
from optimizer import (parse_dds, expected_size, _full_mips, FILETIME_EPOCH_DIFF,
                       is_aircraft_package, is_cockpit_texture, COCKPIT_CAP, MIN_CAP,
                       choose_filter, AUTO_FILTER, PIL_FILTERS)

TEXTURE_EXTS = (".dds", ".ktx2")


def sha256(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _pow2(n: int) -> bool:
    return n > 0 and (n & (n - 1)) == 0


def load_info(path: Path):
    if path.name.lower().endswith(".ktx2"):
        return "ktx2", ktx2.parse_ktx2(path)
    return "dds", parse_dds(path)


def decode_top(path: Path, kind: str, info) -> Optional[np.ndarray]:
    """Decode the top mip to an HxWxC float32 array in the 0..255 domain."""
    if not bcn.is_supported(info.texconv_fmt):
        return None
    if kind == "ktx2":
        data = ktx2.top_mip(path, info)
        return bcn.decode(data, info.texconv_fmt, info.w, info.h)
    hdr = 148 if info.fourcc == "DX10" else 128
    top = bcn.mip_size(info.texconv_fmt, info.w, info.h)
    with open(path, "rb") as fh:
        fh.seek(hdr)
        data = fh.read(top)
    if len(data) != top:
        raise ValueError("truncated top mip")
    return bcn.decode(data, info.texconv_fmt, info.w, info.h)


def psnr(a: np.ndarray, b: np.ndarray) -> float:
    mse = float(np.mean((a - b) ** 2))
    if mse == 0:
        return 99.0
    return 10 * math.log10(255.0 * 255.0 / mse)


def run_verify(original, optimized, cap: int = 1024, filter: str = "LANCZOS",
               min_psnr: float = 24.0, full: bool = False,
               cockpit_cap: int = 0) -> tuple[bool, str]:
    """Run the verification in-process. Returns (passed, console_text)."""
    import contextlib
    import io

    argv = ["--original", str(original), "--optimized", str(optimized), "--cap", str(cap),
            "--filter", filter, "--min-psnr", str(min_psnr)]
    if cockpit_cap:
        argv += ["--cockpit-cap", str(cockpit_cap)]
    if full:
        argv.append("--full")
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = main(argv)
    return rc == 0, buf.getvalue()


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Verify an optimized package against the original.")
    ap.add_argument("--original", required=True)
    ap.add_argument("--optimized", required=True)
    ap.add_argument("--cap", type=int, default=0, help="Max dimension that was requested")
    ap.add_argument("--cockpit-cap", type=int, default=0,
                    help="Aircraft packages: cockpit cap that was requested (0 = protected, up to COCKPIT_CAP)")
    ap.add_argument("--min-psnr", type=float, default=24.0, help="Warn below this PSNR (albedo/detail)")
    ap.add_argument("--filter", default=AUTO_FILTER,
                    choices=[AUTO_FILTER, *PIL_FILTERS],
                    help="Resampling filter the optimizer used (for the reference image); AUTO resolves "
                         "per texture exactly like the optimizer: LANCZOS for exact power-of-two downscales, "
                         "BOX for fractional ratios")
    ap.add_argument("--full", action="store_true", help="Check hashes of every non-texture file")
    args = ap.parse_args(argv)

    orig = Path(args.original).resolve()
    opt = Path(args.optimized).resolve()
    errors: list[str] = []
    warns: list[str] = []

    def rel_files(root: Path) -> dict[str, Path]:
        out = {}
        for dp, _dn, fns in os.walk(root):
            for fn in fns:
                p = Path(dp) / fn
                out[p.relative_to(root).as_posix()] = p
        return out

    of, nf = rel_files(orig), rel_files(opt)
    lo = {k.lower(): k for k in of}
    ln = {k.lower(): k for k in nf}
    # aircraft packages: cockpit/display textures are allowed up to COCKPIT_CAP,
    # or up to --cockpit-cap (max with --cap) when the optimizer downscaled them
    aircraft = is_aircraft_package(orig)
    ck_cap = max(args.cockpit_cap, MIN_CAP) if (aircraft and args.cockpit_cap) else COCKPIT_CAP
    cockpit_resized = 0
    if set(lo) != set(ln):
        for k in sorted(set(lo) - set(ln)):
            errors.append(f"missing in optimized: {lo[k]}")
        for k in sorted(set(ln) - set(lo)):
            errors.append(f"extra in optimized: {ln[k]}")
    tex_keys = {k for k in lo if k.endswith(TEXTURE_EXTS)}

    # ------------------------------------------------------------ textures ---
    resized: list[tuple[str, str, object, object]] = []
    unchanged = 0
    quality: list[tuple[float, str, float, str]] = []
    bad_quality: list[str] = []
    decode_fail: list[str] = []
    for key in sorted(tex_keys & set(ln)):
        o, n = of[lo[key]], nf[ln[key]]
        try:
            kind_o, io_ = load_info(o)
            kind_n, in_ = load_info(n)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{lo[key]}: unreadable texture ({exc})")
            continue
        if kind_o != kind_n:
            errors.append(f"{lo[key]}: container type changed {kind_o} -> {kind_n}")
            continue
        if (io_.w, io_.h) == (in_.w, in_.h):
            if io_.size != in_.size:
                errors.append(f"{lo[key]}: same dims but different size")
            unchanged += 1
            continue

        # --- structural checks on a resized texture
        resized.append((lo[key], kind_o, io_, in_))
        is_cockpit = aircraft and is_cockpit_texture(lo[key])
        if is_cockpit:
            cockpit_resized += 1
        eff_cap = max(args.cap, ck_cap) if (args.cap and is_cockpit) else args.cap
        if eff_cap and max(in_.w, in_.h) > eff_cap:
            errors.append(f"{lo[key]}: {in_.w}x{in_.h} exceeds cap {eff_cap}")
        aspect_o, aspect_n = io_.w / io_.h, in_.w / in_.h
        if _pow2(io_.w) and _pow2(io_.h):
            if abs(aspect_n - aspect_o) > 1e-6:
                errors.append(f"{lo[key]}: aspect changed {io_.w}x{io_.h} -> {in_.w}x{in_.h}")
        elif abs(aspect_n / aspect_o - 1) > 0.005:
            errors.append(f"{lo[key]}: aspect changed {io_.w}x{io_.h} -> {in_.w}x{in_.h}")
        if in_.w > io_.w or in_.h > io_.h:
            errors.append(f"{lo[key]}: texture got bigger")
        if in_.texconv_fmt != io_.texconv_fmt:
            errors.append(f"{lo[key]}: format changed {io_.texconv_fmt} -> {in_.texconv_fmt}")
        want_mips = _full_mips(in_.w, in_.h) if io_.mips > 1 else 1
        if in_.mips != want_mips:
            errors.append(f"{lo[key]}: mip count {in_.mips}, expected {want_mips}")

        if kind_o == "dds":
            if in_.fourcc != io_.fourcc and in_.texconv_fmt != io_.texconv_fmt:
                errors.append(f"{lo[key]}: fourCC changed {io_.fourcc} -> {in_.fourcc}")
            elif io_.fourcc == "DX10" and in_.fourcc != "DX10":
                warns.append(f"{lo[key]}: header style changed DX10 -> {in_.fourcc} (same format)")
            if in_.depth != io_.depth:
                errors.append(f"{lo[key]}: depth changed {io_.depth} -> {in_.depth}")
            exp = expected_size(in_.texconv_fmt, in_.w, in_.h, in_.mips, in_.depth,
                                header=148 if in_.fourcc == "DX10" else 128)
            if exp is not None and exp != in_.size:
                errors.append(f"{lo[key]}: size {in_.size} != theoretical {exp}")
        else:
            # --- KTX2 specific
            if in_.vk != io_.vk:
                errors.append(f"{lo[key]}: vkFormat changed {io_.vk} -> {in_.vk}")
            if in_.dfd != io_.dfd:
                errors.append(f"{lo[key]}: DFD metadata changed")
            if in_.kvd != io_.kvd:
                errors.append(f"{lo[key]}: KVD metadata changed")
            if in_.depth != io_.depth or in_.layers != io_.layers or in_.faces != io_.faces:
                errors.append(f"{lo[key]}: depth/layers/faces changed")
            if in_.supercomp != 0:
                errors.append(f"{lo[key]}: supercompression {in_.supercomp} in output")
            exp = ktx2.estimate_size(in_, in_.w, in_.h, in_.mips)
            if exp != in_.size:
                errors.append(f"{lo[key]}: KTX2 size {in_.size} != theoretical {exp}")
            # levels stored smallest first, no overlaps, level 0 (largest) last
            for i in range(in_.levels - 1):
                if in_.level_offsets[i] < in_.level_offsets[i + 1] + in_.level_lengths[i + 1]:
                    errors.append(f"{lo[key]}: KTX2 level {i} overlaps level {i + 1}")
                    break
            if in_.level_offsets[0] + in_.level_lengths[0] != in_.size:
                errors.append(f"{lo[key]}: KTX2 does not end with level 0 data (trailing bytes?)")

        # --- decode + quality
        try:
            a = decode_top(o, kind_o, io_)
            b = decode_top(n, kind_n, in_)
        except Exception as exc:  # noqa: BLE001
            decode_fail.append(f"{lo[key]}: {exc}")
            continue
        if a is None or b is None:
            continue
        if b.shape[0] != in_.h or b.shape[1] != in_.w:
            errors.append(f"{lo[key]}: decoder returned wrong shape")
            continue
        # reference: original top mip resampled to the new size, each channel on
        # its own (straight alpha, exactly like the optimizer's resize step).
        flt_name = choose_filter(args.filter, io_.w, io_.h, in_.w, in_.h)
        filt = getattr(getattr(Image, "Resampling", Image), flt_name)
        nch = min(a.shape[2], b.shape[2])
        ref = np.stack([np.asarray(Image.fromarray(np.ascontiguousarray(a[..., c])).resize(
            (in_.w, in_.h), filt)) for c in range(nch)], axis=-1).astype(np.float32)
        cand = b[..., :nch].astype(np.float32)
        chans = [c for c in range(nch) if float(ref[..., c].std()) > 0.5]
        if not chans:
            continue  # completely flat texture: nothing meaningful to compare
        v = psnr(ref[..., chans], cand[..., chans])
        x = ref[..., chans].ravel()
        y = cand[..., chans].ravel()
        corr = float(np.corrcoef(x, y)[0, 1])
        quality.append((v, lo[key], corr, io_.texconv_fmt))
        # correlation is only meaningful when the texture actually has contrast
        low_corr = corr < 0.85 and float(ref[..., chans].std()) > 5.0
        if v < args.min_psnr or low_corr:
            bad_quality.append(f"{lo[key]}: PSNR {v:.1f} dB, correlation {corr:.3f}")

    if decode_fail:
        errors.extend("decode failed: " + d for d in decode_fail[:10])
    if bad_quality:
        warns.extend("low visual similarity: " + d for d in bad_quality[:10])

    # ---------------------------------------------------------- layout.json ---
    lo_path, ln_path = orig / "layout.json", opt / "layout.json"
    layout_changed = 0
    if lo_path.exists() != ln_path.exists():
        errors.append("layout.json presence differs")
    if lo_path.exists() and ln_path.exists():
        lj_o = json.loads(lo_path.read_text(encoding="utf-8-sig"))
        lj_n = json.loads(ln_path.read_text(encoding="utf-8-sig"))
        eo, en = lj_o.get("content", []), lj_n.get("content", [])
        if len(eo) != len(en):
            errors.append(f"layout.json entry count {len(eo)} -> {len(en)}")
        if [e.get("path") for e in eo] != [e.get("path") for e in en]:
            errors.append("layout.json entry paths/order changed")
        other_keys = set(lj_o) ^ set(lj_n)
        if other_keys:
            errors.append(f"layout.json top-level keys changed: {other_keys}")
        resized_lower = {r[0].lower() for r in resized}
        resized_sidecars = {k + ".json" for k in resized_lower}
        # entries that already point nowhere in the original package (developer leftovers)
        missing_in_orig = {e["path"].replace("\\", "/").lower() for e in eo
                           if not (orig / e["path"]).exists()}
        stale_missing = 0
        stale_layout = 0
        for a, b in zip(eo, en):
            p = b["path"]
            f = opt / p
            if not f.exists():
                if p.replace("\\", "/").lower() in missing_in_orig:
                    stale_missing += 1
                    if a != b:
                        errors.append(f"layout.json stale entry modified: {p}")
                else:
                    errors.append(f"layout.json lists missing file: {p}")
                continue
            if b.get("size") != f.stat().st_size:
                # some add-ons (FSDT GSX Pro: 5 HTML files) ship a layout.json whose
                # listed size already differs from the file on disk. An untouched
                # entry that was wrong in the original stays as it was (warning);
                # anything else must match the file on disk.
                fo = orig / p
                if a == b and fo.exists() and a.get("size") != fo.stat().st_size:
                    stale_layout += 1
                else:
                    errors.append(f"layout.json size mismatch for {p}: {b.get('size')} vs {f.stat().st_size}")
            pl = p.replace("\\", "/").lower()
            is_resized = pl in resized_lower
            is_sidecar = pl in resized_sidecars
            if is_resized:
                # changed texture: entry must be refreshed from the file on disk
                if a == b:
                    errors.append(f"layout.json entry NOT updated for resized texture: {p}")
                else:
                    layout_changed += 1
                if set(a) != set(b):
                    errors.append(f"layout.json entry keys changed for {p}")
                ft = int((f.stat().st_mtime + FILETIME_EPOCH_DIFF) * 10_000_000)
                if abs(b.get("date", 0) - ft) > 20_000_000:  # 2 s tolerance
                    errors.append(f"layout.json date not refreshed from disk mtime for {p}")
            elif is_sidecar:
                # sidecar of a resized texture: entry may only change if the
                # sidecar's byte length changed (normally it does not)
                if a != b:
                    layout_changed += 1
            elif pl == "layout.json":
                # vendor packages (PMDG) list layout.json inside itself; its
                # self-entry size is checked against the file above and its
                # date must have been refreshed
                if a != b:
                    layout_changed += 1
                    ft = int((f.stat().st_mtime + FILETIME_EPOCH_DIFF) * 10_000_000)
                    if abs(b.get("date", 0) - ft) > 20_000_000:
                        errors.append(f"layout.json self-entry date not refreshed ({p})")
                elif a.get("size") != f.stat().st_size:
                    errors.append(f"layout.json self-entry size is stale ({p})")
            elif a != b:
                # untouched texture / other file: entry must be identical to the original
                errors.append(f"layout.json entry changed for non-resized file: {p}")
        # files on disk that layout.json does not mention (informational)
        listed = {e["path"].replace("\\", "/").lower() for e in en}
        not_listed = [k for k in ln if k.lower() not in listed and k.lower() != "layout.json"]
        if not_listed:
            warns.append(f"{len(not_listed)} file(s) on disk are not listed in layout.json (as in the original)")
        if stale_missing:
            warns.append(f"{stale_missing} layout.json entries point to files that are missing in the original package too (left untouched)")
        if stale_layout:
            warns.append(f"{stale_layout} layout.json entry size(s) were already stale in the original package (left untouched)")

    # ------------------------------------------------------------- sidecars ---
    side_changed = 0
    resized_lower = {r[0].lower() for r in resized}
    for key in sorted(set(lo) & set(ln)):
        if not key.endswith(".json") or key[:-5] not in tex_keys:
            continue
        so = json.loads(of[lo[key]].read_text(encoding="utf-8-sig"))
        sn = json.loads(nf[ln[key]].read_text(encoding="utf-8-sig"))
        dds_key = key[:-5].lower()
        if so == sn:
            continue
        stripped_o = {k: v for k, v in so.items() if k != "SourceFileDate"}
        stripped_n = {k: v for k, v in sn.items() if k != "SourceFileDate"}
        if stripped_o != stripped_n:
            errors.append(f"{key}: sidecar content changed beyond SourceFileDate")
        elif dds_key in resized_lower:
            side_changed += 1
        else:
            errors.append(f"{key}: SourceFileDate changed but texture was not resized")

    # ---------------------------------------------------- other files hashes --
    similar = 0
    hash_exts = (".bgl", ".cgl", ".gltf", ".bin", ".cfg", ".xml", ".spb", ".wasm", ".ini", ".flags", ".bout")
    for key in sorted(set(lo) & set(ln)):
        if key.lower().endswith(TEXTURE_EXTS) or key[:-5].lower() in tex_keys and key.lower().endswith(".json"):
            continue
        if key.lower() == "layout.json":
            continue
        o, n = of[lo[key]], nf[ln[key]]
        if o.stat().st_size != n.stat().st_size:
            errors.append(f"non-texture file size changed: {lo[key]}")
            continue
        if args.full or key.lower().endswith(hash_exts):
            if sha256(o) != sha256(n):
                errors.append(f"non-texture file content changed: {lo[key]}")
            else:
                similar += 1

    # ------------------------------------------------------------- summary ----
    n_dds = sum(1 for r in resized if r[1] == "dds")
    n_ktx = sum(1 for r in resized if r[1] == "ktx2")
    print(f"Orig: {orig}")
    print(f"Opt : {opt}")
    print(f"Files: {len(of)} original, {len(nf)} optimized")
    print(f"Textures: {len(resized)} resized ({n_dds} dds, {n_ktx} ktx2), {unchanged} untouched"
          + (f"  | aircraft cockpit/display resized: {cockpit_resized} (cap {ck_cap} px)" if aircraft else ""))
    if quality:
        groups = (("colour/detail (BC1/BC3)", ("BC1_UNORM", "BC3_UNORM", "BC1_UNORM_SRGB", "BC3_UNORM_SRGB")),
                  ("normal maps (BC5_SNORM)", ("BC5_SNORM",)),
                  ("other formats", tuple(sorted({q[3] for q in quality} - {"BC1_UNORM", "BC3_UNORM", "BC1_UNORM_SRGB", "BC3_UNORM_SRGB", "BC5_SNORM"}))))
        for label, fmts in groups:
            g = sorted(q for q in quality if q[3] in fmts)
            if not g:
                continue
            flt_label = "AUTO (LANCZOS/BOX)" if args.filter == AUTO_FILTER else args.filter
            print(f"Quality {label} vs {flt_label}-downscaled original: "
                  f"PSNR min {g[0][0]:.1f} / median {g[len(g) // 2][0]:.1f} dB, "
                  f"corr min {min(p[2] for p in g):.3f}, n={len(g)}")
            print(f"        weakest: {g[0][1]} ({g[0][0]:.1f} dB, corr {g[0][2]:.3f})")
    print(f"layout.json: {layout_changed} entries updated (sizes verified against disk, dates refreshed)")
    print(f"Sidecars   : {side_changed} SourceFileDate updated")
    print(f"Other files: {similar} hashed & identical")
    for w in warns:
        print("WARN :", w)
    for e in errors[:40]:
        print("ERROR:", e)
    if len(errors) > 40:
        print(f"... and {len(errors) - 40} more errors")
    print("\nRESULT:", "PASS" if not errors else f"FAIL ({len(errors)} errors)")
    return 0 if not errors else 1


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    sys.exit(main())
