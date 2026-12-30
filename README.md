# msfs-scenery-optimizer

Downscales textures of MSFS (2020 format DDS or 2024 format KTX2) community
packages — sceneries **and aircraft** — and rebuilds each package so it can be
dropped back into the Community folder. Tested on MK-STUDIOS LSZH Zurich,
iniBuilds KJFK New York, Tailstrike LKPR Prague, Stalex LFPG and PMDG 777-300ER.

## Download (Windows .exe) and auto-update

Grab **`SceneryOptimizer.exe`** from the
[latest release](https://github.com/FreedomStrider39/msfs-scenery-optimizer/releases/latest)
and put it in any writable folder you like — the app keeps its `work/` folder
(backups, built packages, state, downloaded updates) next to the exe. No Python
installation is needed. Double-click to start.

* On start-up the app asks the GitHub API for the newest release (silently, in
  the background). If it is newer than the built-in version, the button in the
  top bar turns into a green **`● Update vX.Y.Z`** pill.
* Click it to see the release notes and **Download & install**. The new exe is
  saved to `work/updates/`, its size and SHA-256 digest are checked against the
  GitHub release, and the app then restarts: a tiny detached helper waits for
  the old process to exit, swaps the exe and launches the new version.
* **Check updates** (the idle button) runs the same check on demand and reports
  “up to date” in the activity log.
* Command line (no UI): `SceneryOptimizer.exe --version`,
  `--check-update` (exit code 1 = update available) and `--update`
  (download, verify, replace and restart).

```
app.py         PySide6 dashboard (scan, plan, optimize, restore, backups, updates)
updater.py     GitHub release check, verified download, self-replace helper
build.py       builds dist/SceneryOptimizer.exe (icon + version info + PyInstaller)
Scenery Optimizer.bat   double-click launcher for running from source (pythonw app.py)
optimizer.py   inventory + conversion + package rebuild (DDS and KTX2)
ktx2.py        MSFS 2024 KTX 2.0 container parse / rebuild (stdlib only)
bcn.py         BCn decoders used by verify.py (BC5_SNORM decoded here)
verify.py      validates an optimized package against the original
tools/texconv.exe   Microsoft DirectXTex texture converter (dec / enc only)
assets/        dashboard icons (icon.ico for the exe, SVGs generated at runtime)
work/out/      built packages (…-1k / …-cap1024)
work/backup/   untouched originals of every package that was replaced
work/updates/  downloaded update waiting for the restart
work/preview/  dashboard screenshots, side-by-side reference | optimized crops
work/app_state.json   dashboard state (managed packages, cap, backup flag)
work/last-report.json   per-file report of the last run
```

Requirements (from source / to build): Python 3.10+, `pillow`, `PySide6`
(dashboard) and `numpy`, `texture2ddecoder` (verification only); PyInstaller
(`pip install pyinstaller`) to build the exe.

### Building a release

```powershell
# 1. bump APP_VERSION in updater.py
python build.py --clean            # -> dist\SceneryOptimizer.exe (+ SHA-256)
# 2. commit, push, then publish a GitHub release tagged vX.Y.Z and attach the exe
```

The release tag must be `vX.Y.Z` and the asset must be named
`SceneryOptimizer.exe`; `updater.py` looks for exactly that asset in the newest
release. Installed copies update themselves from there.

## Dashboard

Double-click `Scenery Optimizer.bat` (or `python app.py`). It finds the
Community folder from `UserCfg.opt` (Change folder to override), scans all
packages in parallel (DDS + KTX2) and shows: package count, total texture data,
potential saving at 1K, stored backups. Select a package to see its texture
inventory (original resolutions), settings (max size 4096/2048/1024/512, filter,
verify toggle), the live plan and actions:

* **Optimize package / Re-optimize at …** – builds, verifies, backs up the
  original and swaps the result into Community (refuses while MSFS is running).
* **Restore original** – puts the backup back and removes it.
* **Delete backup** – keeps the optimized package, frees the backup space.
  Greyed out when there is no backup for the selected package.
* **Delete all backups** (in the Backups card) – removes every stored backup in
  one go after a confirmation showing how much disk space it frees; greyed out
  when no backups exist.
* **Filters** (above the package list) – filter by type (Scenery, Aircraft,
  Liveries, Add-ons) and by status (Optimized / Not optimized); the counter
  shows "shown of total".
* **Include cockpit textures** – aircraft only, see below.
* **Resampling filter** – Auto (recommended), LANCZOS, BICUBIC, BILINEAR, BOX.

Every job runs in a worker thread with progress in the ACTIVITY panel; the
original is never touched before the build has passed verification.
`python app.py --screenshot out.png --select <package>` renders the window for
UI tests; `--community <dir>` overrides the Community folder for one run.

## Limits: 512 px floor and cockpit / display protection

* **Hard floor: 512 px.** Textures are never shrunk below 512 px on their
  longest side (the dashboard offers 512 as the smallest cap, the CLI refuses
  `--cap` < 512 and clamps `--min-size` to 512). Textures already smaller stay.
* **Aircraft packages** (manifest `content_type` AIRCRAFT/ROTORCRAFT) get the
  aircraft profile automatically: virtual-cockpit / cockpit / panel / gauge /
  instrument-interior textures and anything named like a display (display,
  screen, PFD, ND, EICAS, ECAM, MFD, CDU, FMS, HUD, EFB, FAP, IFE, gauge, GPS)
  are capped at **2048 px (2K)** instead of the package cap. Textures already
  ≤ 2K are left pixel-identical, 4K/8K cockpit maps are reduced to 2K.
* **Include cockpit textures (aircraft only):** the dashboard shows a
  *Cockpit textures* checkbox next to a size combo (2K / 1K / 512 px). Unticked
  (default) keeps the protection above. Ticked, cockpit/display textures are
  downscaled too, to the size chosen in the combo — independent of the normal
  max-size setting — and the plan/confirmation shows how many cockpit maps go
  to that size. The 512 px floor applies here as well. CLI:
  `--cockpit-cap 1024` (refuses values below 512); `--no-protect` treats
  cockpit textures like any other texture (downscales them to `--cap`).
  `verify.py` takes the matching `--cockpit-cap`. The choice is saved per
  package in `work/app_state.json`.

## Aircraft results (cap 1024, cockpit cap 2048)

| Package | Textures | Package before | After | Saved | Resized | Cockpit → 2K |
|---|---|---|---|---|---|---|
| PMDG 777-300ER v2.4.147 | 623 (18× 8K, 77× 4K) | 5,725 MB | 3,241 MB | 2.48 GB (−43 %) | 163 | 9 (365 already ≤ 2K kept) |
| Synaptic A220 v1.0.10, protected | 1,034 (all ≤ 2K) | 4,202 MB | 3,080 MB | 1.12 GB (−27 %) | 351 | 0 (323 kept at ≤ 2K) |
| Synaptic A220 v1.0.10, cockpit included @ 1K | 1,034 (all ≤ 2K) | 4,202 MB | 2,285 MB | 1.92 GB (−46 %) | 543 | 192 → 1K (131 already ≤ 1K kept) |
| FSLTL Traffic Base (estimate) | 4,031 | 48.9 GB | ~5.1 GB | ~43.8 GB (−90 %) | 3,256 | 35 kept |
| Fenix A32X Common (estimate) | 589 | 4.0 GB | ~1.7 GB | ~2.3 GB | 176 | 26 → 2K, 127 kept |
| JustFlight RJ (estimate) | 451 | 8.6 GB | ~3.1 GB | ~5.5 GB | 398 | 29 → 2K, 22 kept |
| iniBuilds A340 (estimate) | 2,098 | 3.2 GB | — | nothing to resize at 1K (all ≤ 1K) | 0 | — |

Synaptic A220 was the first aircraft with the *Include cockpit textures* option:
protected @ 1K gives 3,080 MB (colour median 42.1 dB, normals 48.5 dB,
BC7/other 49.5 dB); with the cockpit maps included at 1K it is 2,285 MB (colour
42.2 dB, normals 48.2 dB, BC7/other 50.9 dB, 543 layout entries + sidecars
refreshed, 514 non-texture files identical, verify PASS). Both builds are in
`work/out/`. In-sim the A220 kept feeling less smooth than the Fenix and the
1K build (2.29 GB) showed no VRAM bottleneck (4.3 GB dedicated + 1.3 GB shared
of 6 GB, GPU ~50 %), so the original 2K textures were restored from backup and
the build was shelved; the A220 is un-optimized in Community.

PMDG 777-300ER was verified (colour median 40.9 dB, normals 51.8 dB, 260
non-texture files identical) and installed in Community (backup in
`work/backup/pmdg-aircraft-77w`). While testing it, a vendor quirk surfaced:
PMDG's `layout.json` lists *itself* in its content list — `_write_layout`
now converges the self-entry's size/date to the written file and `verify.py`
checks it. Not yet tested in-sim (flight deck text and exterior at 1K).

## What Zurich actually contains (findings)

Legacy (2020-format) model-library package, 1,384 files, 2,601 MB:

| Part | Size | Notes |
|---|---|---|
| 555 DDS textures | 1,398 MB | **max 2048 px — there are no 4K/8K textures in this add-on** |
| `mkstudios-LSZH-modellib.BGL` | 697 MB | compiled glTF models; contains **no** embedded images (20,801 texture URIs point at the external DDS files) → geometry, untouched |
| `CGL/120/sai221.cgl` | 480 MB | aerial/ortho imagery container ("FBsA", ~23k embedded PNG tiles) — separate format, not handled yet |
| the rest | ~26 MB | cfg/xml/gltf/bin/json |

Texture formats (all power-of-two, full mip chain, `.PNG.DDS` names):

| Format | fourCC | 2048 px | 1024 px | ≤512 px |
|---|---|---|---|---|
| BC1 (albedo/detail) | `DXT1` | 205 | 74 | 17 |
| BC3 (albedo + alpha) | `DXT5` | 50 | 10 | 71 |
| BC5 signed (normal maps) | `BC5S` | 87 | 31 | 10 |

Directory split: 404 DDS (1,124 MB) in `scenery/LSZH_scenery/texture`, the other
151 DDS (274 MB) in `SimObjects/Landmarks/...` (jetways, Rega doors, glass, …).

Two package quirks discovered on the way:
- Files carry the Windows **EFS "Encrypted"** attribute; `robocopy` fails with
  ERROR 6000 trying to reproduce it. The optimizer uses a plain Python copy
  (reads decrypted, writes normal files).
- Original `layout.json` dates are authoring times and do **not** match the disk
  mtimes (all files are dated at install time). For every resized texture both
  `size` and `date` (current FILETIME) are refreshed, exactly like the standard
  MSFS layout generator does.

## Why the resize pipeline has three steps

`texconv` and Pillow (≥ 9.2) both apply **alpha-weighted filtering** when
resizing RGBA: fully transparent texels lose their RGB (white decal backgrounds
turn black), which causes dark fringes on transparent edges in the sim.
`texture2ddecoder.decode_bc5` (and many quick BC5 decoders) only implement
**unsigned** BC5, so signed normal maps (`BC5S`) look garbled if checked with
them.

Per texture (`optimizer.py`, `_convert_one`):
1. `texconv` decodes the DDS to a straight-alpha RGBA PNG — no resizing in texconv.
2. Pillow resizes **each channel independently**. The filter defaults to
   **Auto**: LANCZOS for exact power-of-two downscales (2K→1K, 4K→1K, 8K→1K …,
   the normal case) and BOX (area average) when a texture needs a fractional /
   non-power-of-two ratio (e.g. 1800×256 → 1024×146). LANCZOS / BICUBIC /
   BILINEAR / BOX can still be forced from the dashboard or with `--filter`.
   For SNORM normals the PNG mapping is order-preserving, so this equals
   filtering in signed space. `verify.py` resolves Auto per texture the same
   way for its reference image.
3. `texconv` re-encodes the PNG to DDS in the **original pixel format/fourCC**
   and regenerates the full mip chain (11 mips for 1K), or keeps 1 mip if the
   original had none.

Then `layout.json` (size + FILETIME date) and the `*.dds.json` sidecar
`SourceFileDate` are updated for every resized texture. Nothing else is touched.

## Workflow for Zurich

```powershell
# 0. one-time: put texconv.exe (DirectXTex release) into tools\
# 1. inventory + savings estimate (nothing written)
python optimizer.py inspect --package "<Community>\mkstudios-airport-lszh-zurich" --cap 1024

# 2. build the optimized copy (original untouched, ~100 s)
python optimizer.py optimize --package "<Community>\mkstudios-airport-lszh-zurich" `
        --out "work\out\mkstudios-airport-lszh-zurich-1k" --cap 1024 --jobs 4 --overwrite

# 3. verify against the original
python verify.py --original "<Community>\mkstudios-airport-lszh-zurich" `
        --optimized "work\out\mkstudios-airport-lszh-zurich-1k" --cap 1024
```

Options: `--cap N` (max dimension, POT, e.g. 512/1024/2048) **or** `--scale f`
(e.g. 0.5); `--min-size` (POT floor, default 128); `--filter`; `--dry-run`;
`--in-place --backup <folder|zip>` to modify the Community package itself after
a backup. `--out` must not be inside the package.

### Installing the result

1. Close MSFS.
2. Rename/move the original `Community\mkstudios-airport-lszh-zurich` to a
   backup location (or use `--in-place --backup`).
3. Copy `work\out\mkstudios-airport-lszh-zurich-1k` into `Community\` **as
   `mkstudios-airport-lszh-zurich`** (same folder name as the original — the
   folder name is the package name; do not keep both copies enabled).
4. Start the sim and check LSZH (decal/glass edges, night lighting, jetways).
   The sim must be restarted after swapping package files.

## Result for Zurich @ cap 1024

- 342 of 555 DDS resized (all 2048 → 1024), 213 untouched (already ≤ 1024).
- DDS: 1,398 MB → 435 MB for the whole set (resized files 1,224 MB → 319 MB).
- Package: **2,601 MB → 1,643 MB (-958 MB, -37%)**; remaining big items are the
  697 MB model BGL and the 480 MB CGL.
- `verify.py`: PASS — 1,384/1,384 files present, 265 non-texture files hashed
  identical, 341 layout entries + sidecars refreshed, headers/mips/sizes exact.
- Quality vs a LANCZOS-downscaled original (top mip):
  - colour/detail BC1/BC3: median 38.7 dB PSNR, min 27.2 dB (n=255)
  - normal maps BC5_SNORM: median 46.9 dB, min 35.1 dB, corr ≥ 0.961 (n=82)
  - one near-flat albedo trips a correlation warning (PSNR 45 dB) — metric
    artefact, not a defect.
- 45 files on disk are not listed in `layout.json` in the *original* package
  either (legacy quirk, e.g. `symbols_v2.png.dds`); left as is.

**In-sim test (LSZH):** passed — smooth, no visual issues reported.

## MSFS 2024 native packages (KTX2)

KJFK (iniBuilds) and LFPG (Stalex) ship **KTX 2.0** textures (`.png.KTX2`)
instead of DDS. `ktx2.py` handles the variant MSFS writes: plain KTX2
(supercompression 0), `vkFormat` = a BCn block format, full mip chain stored
smallest level first, DFD + KVD (`ASOBO_flags`, `ASOBO_opacities`, …). The
conversion reuses the DDS pipeline: top mip → temporary 148-byte DX10 DDS →
texconv decode → PNG → channel-wise Pillow resize → texconv encode (same BCn
format, new mip chain) → rebuild KTX2 with the **original vkFormat, DFD and KVD
bytes**, new dimensions and level index. `.FLAGS` files stay untouched; the
`.KTX2.json` sidecar only gets its `SourceFileDate` patched in place (raw-byte
regex — re-serialising JSON would re-print `InvAvgColor` floats and change the
file length, which then disagrees with `layout.json`).

Other things learned on these packages:
- Non-power-of-two DDS exist (LKPR `LKPR_FECE_WIRE.PNG.DDS`, 1800x256): scaled
  proportionally to 1024x146, full mip chain kept, verify allows ≤0.5 % aspect
  rounding error for non-POT inputs.
- iniBuilds KJFK `layout.json` has 11 entries for `kjfk-scene-*.bgl` files that
  do not exist in the original package either; they are left untouched and
  reported as a note, not an error.
- LKPR `BC5S` mip counts and DDS `KB` sizes above assume full mip chains.
- Some third-party KTX2 packs (SWISS A220-300 Fleet liveries) only align level
  offsets to 4 bytes instead of the block size (8/16) the KTX2 spec asks for —
  `swiss-a220-300-fleet` has 180 of its 260 textures like that, and the sim
  loads them fine. `ktx2.parse_ktx2` accepts 4-byte alignment on read; rebuilt
  files are written fully aligned. Without this the livery textures were
  skipped by the optimizer and `verify.py` failed with "unreadable texture".
  Optimizing that fleet at 1K resizes 120 of 260 textures (853 → 374 MB of
  texture data, package 981 → ~501 MB).
- Symlinked / junctioned Community packages (FSDT GSX: `fsdreamteam-gsx-world-of-jetways`,
  `fsdreamteam-gsx-pro`, `fsdreamteam-gsx-efb`, `fsdreamteam-hud`,
  `fsdreamteam-passengers-2024` are links to `D:\Addon Manager\MSFS\...`) are
  supported since v1.0.3: the backup copies the linked content and installing
  / restoring swaps the files inside the link target, keeping the link itself
  intact. Before that, install failed with "Cannot call rmtree on a symbolic link".
- Some add-ons ship a `layout.json` whose listed size for a file already differs
  from the file on disk (FSDT GSX Pro: 5 HTML files under
  `html_ui/InGamePanels/FSDT_GSX_Panel/`, e.g. `menu_buttons.html` listed as 646
  bytes but 2,174 bytes on disk). `verify.py` now reports an untouched stale
  entry as a warning ("already stale in the original package") instead of an
  error; any entry the optimizer modifies must still match the file on disk.

## Results (cap 1024, all verified PASS)

| Package | Format | Textures resized | Package before | Package after | Saved | Quality (median PSNR) |
|---|---|---|---|---|---|---|
| MK-STUDIOS LSZH Zurich v1.1.2 | DDS | 342 / 555 | 2,601 MiB | 1,643 MiB | 958 MiB (−37 %) | 38.7 dB colour, 46.9 dB normals |
| iniBuilds KJFK v1.1.1 | KTX2 | 704 / 2,085 (4096 & 2048 → 1024) | 5,687 MB | 2,708 MB | 2,979 MB (−52 %) | 38.1 dB colour, 46.2 dB normals |
| Tailstrike LKPR v1.0.4 | DDS | 496 / 713 | 2,473 MB | 1,046 MB | 1,428 MB (−58 %) | 39.1 dB colour, 49.8 dB normals |
| Stalex LFPG v1.0.2 (enhancement) | KTX2 | 4 / 4 (4096 → 1024) | 44.9 MB | 3.0 MB | 41.9 MB (−93 %) | 37.5 dB |

KJFK keeps 2,085 textures in total (1,381 already ≤ 1K); its biggest remaining
item is the 724 MB `kjfk-modellib.BGL` (geometry). LFPG is just a 4-texture
markings enhancement (plus a small BGL), not a full airport scenery — the
saving is tiny in absolute terms.

All four are installed in `Community` under their original folder names, with
originals in `work/backup/<package>`.

## Next steps / limits

- **4K/8K add-ons**: nothing in the code assumes 2K; `--cap 1024` on 4K/8K
  inputs downscales 4096/8192 → 1024 in one LANCZOS pass. BC7/DX10-header DDS
  are mapped via the DXGI table and go through the same PNG path (untested on a
  real BC7 package yet — run `verify.py` after the first one).
- **Per-map caps**: e.g. keep normals at 2K while albedo/COMP go to 1K or 512 —
  easy to add as a rule on the `_ALBD/_NORM/_COMP/_EMIS` suffix.
- **`CGL/120/sai221.cgl` (480 MB)**: aerial imagery tiles; biggest remaining
  win for Zurich but a custom container — needs its own parser/repacker.
- **`modellib.BGL` (697 MB)**: geometry, not a texture target.
- The optimizer has only been exercised on this legacy package; run
  `inspect` → `optimize --dry-run` → `verify` on each new add-on first.
