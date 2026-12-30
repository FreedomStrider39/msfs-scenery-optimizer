#!/usr/bin/env python3
"""
Scenery Optimizer - MSFS 2024 texture downscaler dashboard.

A small PySide6 desktop app around the optimizer/verify engine:
  * scans the Community folder (DDS and KTX2 packages)
  * shows sizes, texture resolutions and potential savings
  * Optimize: build a downscaled copy, verify it, back up the original, swap it in
  * Restore original / Delete backup
  * background threads keep the window responsive; MSFS must be closed to install

Run:  python app.py        (or pythonw app.py for no console)
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import types
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from PySide6.QtCore import Qt, QThread, QTimer, QUrl, Signal
from PySide6.QtGui import QColor, QDesktopServices, QFont, QPainter, QPalette, QPixmap
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QFileDialog, QFrame, QGridLayout, QHBoxLayout,
    QLabel, QMainWindow, QMessageBox, QPlainTextEdit, QProgressBar, QPushButton,
    QScrollArea, QSizePolicy, QVBoxLayout, QWidget,
)

import optimizer
import updater
import verify

# --------------------------------------------------------------------------- #
# Paths / constants
# --------------------------------------------------------------------------- #

FROZEN = getattr(sys, "frozen", False)
ROOT = Path(sys.executable).resolve().parent if FROZEN else Path(__file__).resolve().parent
WORK = ROOT / "work"
OUT_DIR = WORK / "out"
BACKUP_DIR = WORK / "backup"
UPDATES_DIR = WORK / "updates"
STATE_PATH = WORK / "app_state.json"
TEXCONV = (Path(sys._MEIPASS) / "tools" / "texconv.exe") if FROZEN and hasattr(sys, "_MEIPASS") else ROOT / "tools" / "texconv.exe"
APP_VERSION = updater.APP_VERSION
# generated QSS assets go to %TEMP% in the frozen build (the exe's folder may be read-only)
ASSET_DIR = (Path(tempfile.gettempdir()) / "SceneryOptimizer" / "assets") if FROZEN else ROOT / "assets"

SIM_EXES = ("FlightSimulator2024.exe", "FlightSimulator.exe")
CAPS = [4096, 2048, 1024, 512]
COCKPIT_CAPS = [2048, 1024, 512]     # aircraft: sizes offered when cockpit textures are included
COCKPIT_CAP_DEFAULT = 1024           # aircraft: initial choice of the cockpit size combo
FILTERS = ["AUTO", "LANCZOS", "BICUBIC", "BILINEAR", "BOX"]
FILTER_LABELS = {"AUTO": "Auto (recommended)", "LANCZOS": "LANCZOS", "BICUBIC": "BICUBIC",
                 "BILINEAR": "BILINEAR", "BOX": "BOX (area average)"}
CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def fmt_bytes(n: float) -> str:
    n = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if abs(n) < 1024 or unit == "GB":
            if unit in ("B", "KB"):
                return f"{n:,.0f} {unit}"
            return f"{n:,.2f} {unit}" if n < 10 else f"{n:,.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GB"


def short_path(p: str, maxlen: int = 48) -> str:
    if len(p) <= maxlen:
        return p
    return p[: maxlen // 3] + "…" + p[-(maxlen - maxlen // 3 - 1):]


def cap_label(cap: int) -> str:
    return f"{cap // 1024}K" if cap >= 1024 else f"{cap}px"


PKG_KINDS = ("scenery", "aircraft", "livery", "addon")
KIND_LABELS = {"scenery": "Scenery", "aircraft": "Aircraft", "livery": "Liveries",
               "addon": "Add-ons (other)"}
STATUS_FILTERS = (("all", "All statuses"), ("optimized", "Optimized"), ("original", "Not optimized"))


def package_kind(d: dict) -> str:
    """Coarse category used by the package list filter."""
    ct = str(d.get("content_type") or "").strip().lower()
    if ct == "scenery":
        return "scenery"
    if ct == "aircraft":
        return "aircraft"
    if ct == "livery":
        return "livery"
    if d.get("aircraft"):
        return "aircraft"
    return "addon"


def find_default_community() -> Path | None:
    base = Path(os.environ.get("LOCALAPPDATA", "")) / "Packages" / "Microsoft.Limitless_8wekyb3d8bbwe" / "LocalCache"
    cfg = base / "UserCfg.opt"
    if cfg.exists():
        try:
            for line in cfg.read_text(encoding="utf-8", errors="ignore").splitlines():
                m = re.match(r'\s*InstalledPackagesPath\s+"(.+)"', line)
                if m:
                    return Path(m.group(1)) / "Community"
        except OSError:
            pass
    fallback = base / "Packages" / "Community"
    return fallback if fallback.exists() else None


def sim_running() -> bool:
    if os.name != "nt":
        return False
    try:
        for exe in SIM_EXES:
            out = subprocess.run(["tasklist", "/FI", f"IMAGENAME eq {exe}", "/NH"],
                                 capture_output=True, text=True, creationflags=CREATE_NO_WINDOW,
                                 timeout=10).stdout
            if exe.lower() in out.lower():
                return True
    except Exception:  # noqa: BLE001
        pass
    return False


def load_state() -> dict:
    try:
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {"community_override": None, "packages": {}}


def save_state(state: dict) -> None:
    WORK.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps(state, indent=2), encoding="utf-8")


def dir_stats(root: Path) -> tuple[int, int]:
    files = 0
    size = 0
    for dp, _dn, fns in os.walk(root):
        for fn in fns:
            try:
                size += os.path.getsize(os.path.join(dp, fn))
                files += 1
            except OSError:
                pass
    return files, size


def is_link(p: Path) -> bool:
    """True for a symbolic link, directory junction or any other reparse point."""
    try:
        st = os.lstat(p)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    attrs = getattr(st, "st_file_attributes", 0)
    return bool(attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))


def remove_path(p: Path) -> None:
    """Delete a file / directory tree without ever following symlinks or junctions.

    A link itself is removed (os.rmdir for directory links, os.unlink for file
    links) and its target is left untouched. Read-only files are cleared first.
    """
    try:
        st = os.lstat(p)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st.st_mode) or (
            getattr(st, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)):
        try:
            os.rmdir(p)          # directory symlink / junction: removes the link only
        except OSError:
            os.unlink(p)         # file symlink
        return
    if stat.S_ISDIR(st.st_mode):
        for child in list(os.scandir(p)):
            remove_path(Path(child.path))
        os.rmdir(p)
        return
    try:
        os.chmod(p, stat.S_IWRITE | stat.S_IREAD)
    except OSError:
        pass
    os.unlink(p)


def package_install_dir(pkg_path: Path) -> Path:
    """Directory that actually holds the package files.

    Some packages (e.g. FSDT GSX installed by its Addon Manager) are symlinks
    or junctions in Community pointing to another drive. The link must stay
    intact, so the files are swapped inside its target instead.
    """
    return Path(os.path.realpath(pkg_path)) if is_link(pkg_path) else pkg_path


def replace_dir_contents(target: Path, source: Path) -> None:
    """Make `target` hold exactly the contents of `source` (target kept as a dir)."""
    target.mkdir(parents=True, exist_ok=True)
    for child in list(target.iterdir()):
        remove_path(child)
    for child in list(source.iterdir()):
        dst = target / child.name
        if child.is_dir() and not is_link(child):
            shutil.copytree(child, dst)
        else:
            shutil.copy2(child, dst)


def backup_stats() -> tuple[int, int]:
    if not BACKUP_DIR.exists():
        return 0, 0
    total, n = 0, 0
    for d in BACKUP_DIR.iterdir():
        if d.is_dir():
            total += dir_stats(d)[1]
            n += 1
    return n, total


# --------------------------------------------------------------------------- #
# Scanning / planning (background)
# --------------------------------------------------------------------------- #

def scan_package(d: Path) -> dict:
    m = {}
    try:
        m = json.loads((d / "manifest.json").read_text(encoding="utf-8-sig"))
    except Exception:  # noqa: BLE001
        pass
    # Inventory the original: for an already-optimized package that is the backup,
    # because every plan / re-optimization starts from the original.
    backup = BACKUP_DIR / d.name
    inv_src = backup if backup.exists() else d
    protect = optimizer.is_aircraft_package(inv_src)
    items, _problems = optimizer.build_inventory(inv_src, 1024, None, optimizer.MIN_CAP, protect=protect)
    protected = sum(1 for i in items if i.action == "protected")
    cockpit = sum(1 for i in items if i.action == "cockpit")
    res: dict[str, int] = {}
    for it in items:
        key = f"{it.info.w}x{it.info.h}"
        res[key] = res.get(key, 0) + 1
    resize = [i for i in items if i.action in ("resize", "cockpit")]
    tex_bytes = sum(i.info.size for i in items)
    est_after = sum((i.est_size if i.action in ("resize", "cockpit") else i.info.size) for i in items)
    files, pkg_bytes = dir_stats(d)                 # what is installed in Community right now
    orig_bytes = dir_stats(inv_src)[1]              # size of the original package
    ktx2 = sum(1 for i in items if i.kind == "ktx2")
    return {
        "name": d.name, "path": str(d), "root": str(d.parent),
        "title": str(m.get("title") or d.name), "creator": str(m.get("creator") or ""),
        "version": str(m.get("package_version") or ""), "content_type": str(m.get("content_type") or ""),
        "textures": len(items), "ktx2": ktx2, "dds": len(items) - ktx2,
        "tex_bytes": tex_bytes, "est_bytes_1024": est_after, "resize_1024": len(resize),
        "pkg_bytes": pkg_bytes, "orig_bytes": orig_bytes, "files": files, "resolutions": res,
        "inventory_source": "backup" if inv_src != d else "package",
        "aircraft": protect, "protected": protected, "cockpit": cockpit,
    }


class ScanWorker(QThread):
    pkg_ready = Signal(dict)
    all_done = Signal()

    def __init__(self, packages: list[Path], parent=None):
        super().__init__(parent)
        self.packages = packages

    def run(self) -> None:
        if self.packages:
            workers = max(1, min(6, len(self.packages)))
            with ThreadPoolExecutor(max_workers=workers) as ex:
                futs = {ex.submit(scan_package, d): d for d in self.packages}
                for f in as_completed(futs):
                    try:
                        self.pkg_ready.emit(f.result())
                    except Exception as exc:  # noqa: BLE001
                        self.pkg_ready.emit({"name": futs[f].name, "path": str(futs[f]), "error": str(exc)})
        self.all_done.emit()


class PlanWorker(QThread):
    planned = Signal(int, dict)

    def __init__(self, token: int, src: Path, cap: int, protect: bool = False,
                 cockpit_cap: int = 0, parent=None):
        super().__init__(parent)
        self.token, self.src, self.cap, self.protect = token, src, cap, protect
        self.cockpit_cap = int(cockpit_cap or 0)   # 0 = cockpit textures not included (protected at 2K)

    def run(self) -> None:
        try:
            items, _ = optimizer.build_inventory(self.src, self.cap, None, optimizer.MIN_CAP, protect=self.protect,
                                                 cockpit_cap=self.cockpit_cap or None)
            resize = [i for i in items if i.action in ("resize", "cockpit")]
            est = sum((i.est_size if i.action in ("resize", "cockpit") else i.info.size) for i in items)
            res: dict[str, int] = {}
            fmts = set()
            for it in items:
                key = f"{it.info.w}x{it.info.h}"
                res[key] = res.get(key, 0) + 1
                fmts.add(it.info.texconv_fmt or it.info.fourcc)
            self.planned.emit(self.token, {
                "resized": len(resize), "textures": len(items),
                "tex_bytes": sum(i.info.size for i in items), "est_bytes": est,
                "resolutions": res, "formats": sorted(fmts),
                "dds": sum(1 for i in items if i.kind == "dds"),
                "ktx2": sum(1 for i in items if i.kind == "ktx2"),
                "protected": sum(1 for i in items if i.action == "protected"),
                "cockpit": sum(1 for i in items if i.action == "cockpit"),
                "aircraft": self.protect,
                "cockpit_cap": optimizer.effective_cockpit_cap(self.cockpit_cap),
                "cockpit_included": bool(self.cockpit_cap),
            })
        except Exception as exc:  # noqa: BLE001
            self.planned.emit(self.token, {"error": str(exc)})


# --------------------------------------------------------------------------- #
# Job worker (optimize / restore / delete backup)
# --------------------------------------------------------------------------- #

class JobWorker(QThread):
    logline = Signal(str)
    progress = Signal(int, int)      # done, total (total <= 0 -> busy/indeterminate)
    stage = Signal(str)
    done = Signal(dict)
    failed = Signal(str)

    def __init__(self, action: str, name: str, pkg_path: Path, cap: int = 1024,
                 filter_name: str = "LANCZOS", do_verify: bool = True, jobs: int = 0,
                 cockpit_cap: int = 0, parent=None):
        super().__init__(parent)
        self.action, self.name, self.pkg_path = action, name, pkg_path
        self.cap, self.filter, self.do_verify = cap, filter_name, do_verify
        self.cockpit_cap = int(cockpit_cap or 0)   # 0 = cockpit textures not included (protected at 2K)
        self.jobs = jobs or max(1, min(8, (os.cpu_count() or 4) // 2))
        self.backup = BACKUP_DIR / name
        self.out_dir = OUT_DIR / f"{name}-cap{cap}"

    def log(self, s: str) -> None:
        self.logline.emit(s)

    # ------------------------------------------------------------------ run --
    def run(self) -> None:
        try:
            if self.action == "optimize":
                res = self._optimize()
            elif self.action == "restore":
                res = self._restore()
            elif self.action == "delete_all_backups":
                res = self._delete_all_backups()
            else:
                res = self._delete_backup()
            self.done.emit(res)
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(str(exc))

    # ------------------------------------------------------------- optimize --
    def _optimize(self) -> dict:
        name = self.name
        if sim_running():
            raise RuntimeError("MSFS is running. Close the simulator before optimizing.")
        src = self.backup if self.backup.exists() else self.pkg_path
        self.log(f"Optimizing {name} → cap {self.cap}px, filter {self.filter}")
        self.log(f"  source  : {'backup (original)' if src == self.backup else 'Community package'}")

        self.stage.emit("Scanning textures")
        self.progress.emit(0, 0)
        protect = optimizer.is_aircraft_package(src)
        ck_arg = (self.cockpit_cap or None) if protect else None
        ck_cap = optimizer.effective_cockpit_cap(ck_arg)
        items, problems = optimizer.build_inventory(src, self.cap, None, optimizer.MIN_CAP, protect=protect,
                                                    cockpit_cap=ck_arg)
        resize = [i for i in items if i.action in ("resize", "cockpit")]
        protected = [i for i in items if i.action == "protected"]
        cockpit = [i for i in items if i.action == "cockpit"]
        for p in problems[:5]:
            self.log("  skipped: " + p)
        if protect:
            state = ("included" if ck_arg else "protected")
            self.log(f"  aircraft profile ({state}): cockpit/display textures capped at {ck_cap} px "
                     f"({len(cockpit)} to cap, {len(protected)} already <= {ck_cap} px kept untouched)")
        if not resize:
            self.log("Nothing to resize at this cap — the package is already at or below the limit.")
            return {"action": "optimize", "name": name, "noop": True}
        self.log(f"  plan    : {len(resize)} of {len(items)} textures to resize (floor {optimizer.MIN_CAP} px)")

        out = self.out_dir
        if out.exists():
            shutil.rmtree(out)
        self.stage.emit("Copying package")
        self.progress.emit(0, 0)
        optimizer._copy_package(src, out)

        jobs = max(1, self.jobs)
        tconv_args = types.SimpleNamespace(filter=self.filter)
        changed: dict[str, optimizer.Item] = {}
        failed: list[optimizer.Item] = []
        done_n = 0
        total = len(resize)
        t0 = time.time()
        self.stage.emit("Converting textures")
        self.progress.emit(0, total)
        with ThreadPoolExecutor(max_workers=jobs) as pool:
            futs = {pool.submit(optimizer._convert_one, it, tconv_args, out, TEXCONV): it for it in resize}
            for fut in as_completed(futs):
                it = fut.result()
                done_n += 1
                if it.action == "resized":
                    changed[it.rel] = it
                else:
                    failed.append(it)
                self.progress.emit(done_n, total)
                if done_n % 50 == 0 and done_n < total:
                    self.log(f"  converted {done_n}/{total} ({time.time() - t0:.0f}s)")
        if failed:
            self.log(f"  WARNING: {len(failed)} texture(s) failed and were left as originals")
            for it in failed[:8]:
                self.log(f"    {it.rel}: {it.note}")

        tot_e, updated, notes = optimizer._update_layout(out, changed, dry_run=False)
        self.log(f"  layout.json: {updated}/{tot_e} entries refreshed")
        for n in notes[:5]:
            self.log("    note: " + n)
        old_b = sum(i.info.size for i in changed.values())
        new_b = sum(i.new_size for i in changed.values())
        self.log(f"  converted  : {len(changed)} textures, {fmt_bytes(old_b)} → {fmt_bytes(new_b)} "
                 f"({fmt_bytes(old_b - new_b)} saved) in {time.time() - t0:.0f}s")

        verified = False
        if self.do_verify:
            self.stage.emit("Verifying result")
            self.progress.emit(0, 0)
            ok, text = verify.run_verify(src, out, cap=self.cap, filter=self.filter, cockpit_cap=self.cockpit_cap)
            for line in text.splitlines():
                if line.startswith(("Textures:", "Quality", "        weakest", "layout.json", "Sidecars",
                                    "Other files", "WARN", "ERROR", "RESULT")):
                    self.log("  " + line.strip())
            if not ok:
                raise RuntimeError("Verification failed — the Community package was NOT changed.")
            verified = True
        else:
            self.log("  verification skipped")

        if sim_running():
            raise RuntimeError("MSFS was started during the job. Package not installed — close the sim and retry.")

        self.stage.emit("Backing up original")
        self.progress.emit(0, 0)
        if not self.backup.exists():
            optimizer._copy_package(self.pkg_path, self.backup)
            self.log(f"  backup     : original stored in work\\backup\\{name}")
        else:
            self.log("  backup     : existing original kept")

        # measure the original from the backup: src/self.pkg_path is replaced below
        n_src, b_src = dir_stats(self.backup)
        self.stage.emit("Installing")
        self.progress.emit(0, 0)
        target = package_install_dir(self.pkg_path)
        if target != self.pkg_path:
            self.log(f"  note       : Community entry is a link → updating its target {target}")
        replace_dir_contents(target, out)
        n_new, b_new = dir_stats(target)
        n_out, _ = dir_stats(out)
        if n_new != n_out:
            raise RuntimeError("installed copy is incomplete — restore the original from the backup")
        self.log(f"  installed  : {n_new} files, {fmt_bytes(b_new)} (was {fmt_bytes(b_src)})")
        return {"action": "optimize", "name": name, "cap": self.cap, "filter": self.filter,
                "resized": len(changed), "failed": len(failed), "verified": verified,
                "orig_bytes": b_src, "new_bytes": b_new, "files": n_new,
                "cockpit_cap": self.cockpit_cap, "aircraft": protect}

    # -------------------------------------------------------------- restore --
    def _restore(self) -> dict:
        if sim_running():
            raise RuntimeError("MSFS is running. Close the simulator before restoring.")
        if not self.backup.exists():
            raise RuntimeError("No backup found for this package.")
        self.stage.emit("Restoring original")
        self.progress.emit(0, 0)
        replace_dir_contents(package_install_dir(self.pkg_path), self.backup)
        remove_path(self.backup)
        self.log("Original restored and backup removed.")
        return {"action": "restore", "name": self.name}

    # --------------------------------------------------------- delete backup --
    def _delete_backup(self) -> dict:
        if not self.backup.exists():
            raise RuntimeError("No backup found for this package.")
        self.stage.emit("Deleting backup")
        self.progress.emit(0, 0)
        remove_path(self.backup)
        self.log("Backup deleted. The optimized package stays installed; it can no longer be restored.")
        return {"action": "delete_backup", "name": self.name}

    # ---------------------------------------------------- delete all backups --
    def _delete_all_backups(self) -> dict:
        dirs = [p for p in sorted(BACKUP_DIR.iterdir()) if p.is_dir()] if BACKUP_DIR.exists() else []
        if not dirs:
            return {"action": "delete_all_backups", "names": [], "bytes": 0}
        self.stage.emit("Deleting all backups")
        self.progress.emit(0, len(dirs))
        names: list[str] = []
        freed = 0
        for i, p in enumerate(dirs, 1):
            try:
                freed += dir_stats(p)[1]
            except OSError:
                pass
            remove_path(p)
            names.append(p.name)
            self.progress.emit(i, len(dirs))
            self.log(f"  deleted backup: {p.name}")
        self.log(f"All backups deleted: {len(names)} package(s), {fmt_bytes(freed)} freed. "
                 f"Optimized packages stay installed but can no longer be restored.")
        return {"action": "delete_all_backups", "names": names, "bytes": freed}


# --------------------------------------------------------------------------- #
# Stylesheet
# --------------------------------------------------------------------------- #

QSS = """
* { font-family: "Segoe UI"; font-size: 10pt; color: #E8ECF4; }
QMainWindow, QWidget#root { background-color: #0D1017; }
QFrame#header { background-color: #11151D; border-bottom: 1px solid #1E2532; }
QLabel#logo { background: qlineargradient(x1:0,y1:0,x2:1,y2:1, stop:0 #4D8DFF, stop:1 #7C5CFF);
              border-radius: 10px; color: #FFFFFF; font-family: "Segoe UI"; font-weight: 700; font-size: 14pt; }
QLabel#appTitle { font-family: "Segoe UI Semibold"; font-size: 14pt; color: #F4F7FC; }
QLabel#appSub { color: #8B95A8; font-size: 9pt; }
QLabel#pathChip { background-color: #171C27; border: 1px solid #222938; border-radius: 8px;
                  color: #9AA6BC; padding: 6px 12px; font-size: 9pt; }
QLabel#simPill { background-color: #3A2E12; color: #FBBF24; border: 1px solid #5C4817;
                 border-radius: 10px; padding: 4px 10px; font-size: 8.5pt; font-family: "Segoe UI Semibold"; }
QPushButton#updateBtn { background-color: transparent; border: 1px solid #222938; border-radius: 8px;
                        color: #8B95A8; padding: 6px 12px; font-size: 9pt; }
QPushButton#updateBtn:hover { color: #DCE3EF; background-color: #1B2230; border-color: #2A3345; }
QPushButton#updatePill { background-color: #12352C; border: 1px solid #1C5444; border-radius: 8px;
                         color: #4ADE9F; padding: 6px 12px; font-size: 9pt; font-family: "Segoe UI Semibold"; }
QPushButton#updatePill:hover { background-color: #174538; border-color: #236753; color: #6EE7B7; }
QPushButton#updatePill:disabled { background-color: #12241F; border-color: #1B3A31; color: #3F8F72; }
QFrame#statCard { background-color: #141821; border: 1px solid #222938; border-radius: 12px; }
QLabel#statTitle { color: #8B95A8; font-size: 8pt; font-family: "Segoe UI Semibold"; }
QLabel#statValue { color: #F4F7FC; font-size: 16pt; font-family: "Segoe UI Semibold"; }
QLabel#statSub { color: #6B768B; font-size: 8.5pt; }
QFrame#panel { background-color: #141821; border: 1px solid #222938; border-radius: 12px; }
QLabel#section { color: #8B95A8; font-size: 8pt; font-family: "Segoe UI Semibold"; }
QLabel#panelTitle { color: #F4F7FC; font-size: 11.5pt; font-family: "Segoe UI Semibold"; }
QScrollArea { background: transparent; border: none; }
QScrollArea > QWidget > QWidget { background: transparent; }
QFrame#row { background-color: #121722; border: 1px solid #1D2432; border-radius: 10px; }
QFrame#row:hover { background-color: #161C29; border-color: #2C374D; }
QFrame#row[selected="true"] { background-color: #17233A; border: 1px solid #3A5FA6; }
QLabel#rowTitle { font-family: "Segoe UI Semibold"; font-size: 10.5pt; color: #EDF1F8; }
QLabel#rowMeta { color: #7C879C; font-size: 8.5pt; }
QLabel#rowSize { font-family: "Segoe UI Semibold"; font-size: 10pt; color: #DCE3EF; }
QFrame#row[selected="true"] QLabel#rowSize { color: #FFFFFF; }
QLabel#pill { border-radius: 9px; padding: 3px 10px; font-size: 8pt; font-family: "Segoe UI Semibold"; }
QLabel#pill[state="optimized"] { background-color: #12352C; color: #4ADE9F; border: 1px solid #1C5444; }
QLabel#pill[state="original"] { background-color: #1B2230; color: #8B95A8; border: 1px solid #262F41; }
QLabel#pill[state="none"] { background-color: transparent; color: #5D6678; border: 1px solid #1E2532; }
QFrame#hline { background-color: #1E2532; max-height: 1px; min-height: 1px; border: none; }
QLabel#detailTitle { font-family: "Segoe UI Semibold"; font-size: 14pt; color: #F4F7FC; }
QLabel#detailMeta { color: #9AA6BC; font-size: 9pt; }
QLabel#detailPath { color: #5D6678; font-size: 8.5pt; }
QFrame#chip { background-color: #11151D; border: 1px solid #1F2736; border-radius: 8px; }
QLabel#chipRes { font-family: "Segoe UI Semibold"; font-size: 9.5pt; color: #DCE3EF; }
QLabel#chipCount { color: #7C879C; font-size: 8.5pt; }
QLabel#muted { color: #8B95A8; font-size: 9pt; }
QLabel#planBox { background-color: #10141C; border: 1px solid #1E2532; border-radius: 8px; padding: 5px 10px;
                 color: #B9C4D6; font-size: 9pt; }
QLabel#hint { color: #6B768B; font-size: 8.5pt; }
QLabel#hintWarn { color: #FBBF24; font-size: 8.5pt; }
QComboBox { background-color: #11151D; border: 1px solid #262F41; border-radius: 8px; padding: 6px 10px; color: #DCE3EF; min-height: 20px; }
QComboBox:hover { border-color: #3A465E; }
QComboBox::drop-down { border: none; width: 30px; }
QComboBox::down-arrow { image: url(@CHEVRON@); width: 12px; height: 8px; margin-right: 10px; }
QComboBox QAbstractItemView { background-color: #171C27; border: 1px solid #2A3345; selection-background-color: #24365A;
                              selection-color: #FFFFFF; outline: none; padding: 4px; }
QCheckBox { color: #B9C4D6; font-size: 9pt; spacing: 8px; }
QCheckBox::indicator { width: 16px; height: 16px; border-radius: 4px; border: 1px solid #36425A; background-color: #11151D; }
QCheckBox::indicator:hover { border-color: #4D8DFF; }
QCheckBox::indicator:checked { background-color: #4D8DFF; border-color: #4D8DFF; image: url(@CHECK@); }
QPushButton { background-color: #1B2230; border: 1px solid #2A3345; border-radius: 8px; padding: 7px 14px; color: #DCE3EF; }
QPushButton:hover { background-color: #232B3C; border-color: #3A465E; }
QPushButton:pressed { background-color: #182030; }
QPushButton:disabled { color: #566074; background-color: #151A23; border-color: #1E2532; }
QPushButton#primary { background-color: #4D8DFF; border: 1px solid #4D8DFF; color: #FFFFFF;
                      font-family: "Segoe UI Semibold"; font-size: 10.5pt; padding: 11px 16px; }
QPushButton#primary:hover { background-color: #6AA0FF; border-color: #6AA0FF; }
QPushButton#primary:pressed { background-color: #3A78E8; border-color: #3A78E8; }
QPushButton#primary:disabled { background-color: #22314F; border-color: #22314F; color: #7081A0; }
QPushButton#danger { color: #F0A3A3; }
QPushButton#danger:hover { background-color: #2A1A1E; border-color: #5A2E33; }
QPushButton#danger:disabled { color: #566074; background-color: #151A23; border-color: #1E2532; }
QPushButton#linkDanger { background-color: transparent; border: 1px solid transparent; color: #F0A3A3;
                          padding: 2px 0px; font-size: 8.5pt; text-align: left; }
QPushButton#linkDanger:hover { color: #FFC9C9; background-color: transparent; border-color: transparent; }
QPushButton#linkDanger:pressed { color: #E08B8B; background-color: transparent; }
QPushButton#linkDanger:disabled { color: #3E4656; background-color: transparent; border-color: transparent; }
QPushButton#ghost { background-color: transparent; border: 1px solid transparent; color: #8B95A8; padding: 6px 10px; }
QPushButton#ghost:hover { color: #DCE3EF; background-color: #1B2230; border-color: #2A3345; }
QPlainTextEdit#log { background-color: #0F131B; border: 1px solid #1D2432; border-radius: 8px; color: #A9B4C8;
                     font-family: Consolas; font-size: 8.5pt; padding: 6px; selection-background-color: #2A3E63; }
QProgressBar { background-color: #11151D; border: 1px solid #1E2532; border-radius: 4px; max-height: 8px; min-height: 8px; text-align: center; color: transparent; }
QProgressBar::chunk { background-color: #4D8DFF; border-radius: 3px; }
QLabel#status { color: #9AA6BC; font-size: 9pt; }
QScrollBar:vertical { background: transparent; width: 10px; margin: 2px; }
QScrollBar::handle:vertical { background: #2A3345; border-radius: 4px; min-height: 30px; }
QScrollBar::handle:vertical:hover { background: #3A465E; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: transparent; }
QToolTip { background-color: #1B2230; color: #DCE3EF; border: 1px solid #2A3345; padding: 4px 6px; }
QMessageBox { background-color: #141821; }
QMessageBox QLabel { color: #E8ECF4; }
"""


# --------------------------------------------------------------------------- #
# Update workers (GitHub releases)
# --------------------------------------------------------------------------- #

class UpdateCheckWorker(QThread):
    checked = Signal(dict)      # release info from updater.check_latest()
    failed = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.manual = False

    def run(self) -> None:
        try:
            self.checked.emit(updater.check_latest())
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(str(exc))


class UpdateDownloadWorker(QThread):
    progress = Signal(int, int)  # bytes done, total
    downloaded = Signal(str)     # path of the staged .exe
    failed = Signal(str)

    def __init__(self, asset: dict, dest: Path, parent=None):
        super().__init__(parent)
        self.asset, self.dest = asset, dest

    def run(self) -> None:
        try:
            path = updater.download_asset(self.asset, self.dest,
                                          progress=lambda d, t: self.progress.emit(d, t))
            self.downloaded.emit(str(path))
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(str(exc))


# --------------------------------------------------------------------------- #
# Small widgets
# --------------------------------------------------------------------------- #

def repolish(w: QWidget) -> None:
    w.style().unpolish(w)
    w.style().polish(w)


def build_stylesheet() -> str:
    """Write the tiny SVG assets (combo chevron, check mark) and return the QSS."""
    assets = ASSET_DIR
    assets.mkdir(parents=True, exist_ok=True)
    chev = assets / "chevron-down.svg"
    chev.write_text('<svg xmlns="http://www.w3.org/2000/svg" width="12" height="8" viewBox="0 0 12 8">'
                    '<path d="M1 1.5 L6 6.5 L11 1.5" fill="none" stroke="#8B95A8" stroke-width="1.8" '
                    'stroke-linecap="round" stroke-linejoin="round"/></svg>', encoding="utf-8")
    chk = assets / "check.svg"
    chk.write_text('<svg xmlns="http://www.w3.org/2000/svg" width="12" height="10" viewBox="0 0 12 10">'
                   '<path d="M1.5 5.2 L4.6 8.2 L10.5 1.8" fill="none" stroke="#FFFFFF" stroke-width="2" '
                   'stroke-linecap="round" stroke-linejoin="round"/></svg>', encoding="utf-8")
    return QSS.replace("@CHEVRON@", chev.as_posix()).replace("@CHECK@", chk.as_posix())


class StatCard(QFrame):
    def __init__(self, title: str, parent=None):
        super().__init__(parent)
        self.setObjectName("statCard")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 8, 16, 8)
        lay.setSpacing(0)
        self.t = QLabel(title.upper())
        self.t.setObjectName("statTitle")
        self.v = QLabel("—")
        self.v.setObjectName("statValue")
        self.s = QLabel("")
        self.s.setObjectName("statSub")
        self.lay = lay
        lay.addWidget(self.t)
        lay.addWidget(self.v)
        lay.addWidget(self.s)

    def set(self, value: str, sub: str = "") -> None:
        self.v.setText(value)
        self.s.setText(sub)


class PackageRow(QFrame):
    clicked = Signal(str)

    def __init__(self, name: str, parent=None):
        super().__init__(parent)
        self.name = name
        self.setObjectName("row")
        self.setCursor(Qt.PointingHandCursor)
        self.setProperty("selected", "false")
        lay = QHBoxLayout(self)
        lay.setContentsMargins(14, 9, 12, 9)
        lay.setSpacing(12)
        left = QVBoxLayout()
        left.setSpacing(1)
        self.title = QLabel(name)
        self.title.setObjectName("rowTitle")
        self.meta = QLabel("")
        self.meta.setObjectName("rowMeta")
        left.addWidget(self.title)
        left.addWidget(self.meta)
        lay.addLayout(left, 1)
        right = QVBoxLayout()
        right.setSpacing(1)
        self.size = QLabel("")
        self.size.setObjectName("rowSize")
        self.size.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.tex = QLabel("")
        self.tex.setObjectName("rowMeta")
        self.tex.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        right.addWidget(self.size)
        right.addWidget(self.tex)
        lay.addLayout(right)
        self.pill = QLabel("Original")
        self.pill.setObjectName("pill")
        self.pill.setAlignment(Qt.AlignCenter)
        self.pill.setMinimumWidth(92)
        self.pill.setProperty("state", "original")
        lay.addWidget(self.pill)

    def mousePressEvent(self, event):  # noqa: N802
        self.clicked.emit(self.name)
        super().mousePressEvent(event)

    def set_selected(self, on: bool) -> None:
        self.setProperty("selected", "true" if on else "false")
        repolish(self)

    def update_data(self, d: dict, managed: dict | None) -> None:
        title = d.get("title") or self.name
        fm = self.title.fontMetrics()
        self.title.setText(fm.elidedText(title, Qt.ElideRight, 330))
        self.title.setToolTip(f"{d.get('title', self.name)}\n{d.get('path', '')}")
        bits = [b for b in (d.get("creator") or "", f"v{d['version']}" if d.get("version") else "",
                            (d.get("content_type") or "").upper()) if b]
        tex = d.get("textures", 0)
        self.meta.setText("  ·  ".join(bits + ([f"{tex:,} textures"] if tex else ["no textures"])))
        self.size.setText(fmt_bytes(d.get("pkg_bytes", 0)))
        kinds = []
        if d.get("dds"):
            kinds.append(f"{d['dds']:,} dds")
        if d.get("ktx2"):
            kinds.append(f"{d['ktx2']:,} ktx2")
        self.tex.setText("  ·  ".join(kinds) if kinds else "—")
        if not tex:
            state, text = "none", "No textures"
        elif managed:
            state, text = "optimized", f"Optimized {cap_label(managed.get('cap', 1024))}"
        else:
            state, text = "original", "Original"
        self.pill.setProperty("state", state)
        self.pill.setText(text)
        repolish(self.pill)


# --------------------------------------------------------------------------- #
# Detail panel
# --------------------------------------------------------------------------- #

class DetailPanel(QFrame):
    optimize_requested = Signal(str, int, str, bool, int)   # name, cap, filter, verify, cockpit_cap (0 = protected)
    restore_requested = Signal(str)
    delete_backup_requested = Signal(str)
    settings_changed = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("panel")
        # flexible width: the split below gives it ~1/3 of the window and its
        # content minimum (chips, settings, plan) always wins over that ratio,
        # so nothing is clipped at higher DPI / font scaling
        self.setMinimumWidth(360)
        self.setMaximumWidth(620)
        self.current: dict | None = None
        self.managed: dict | None = None
        self._busy = False
        self._container_text = ""

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        # scrollable body (info + settings) so the panel never squeezes widgets
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setFrameShape(QFrame.NoFrame)
        body = QWidget()
        lay = QVBoxLayout(body)
        lay.setContentsMargins(20, 12, 16, 4)
        lay.setSpacing(4)
        scroll.setWidget(body)
        outer.addWidget(scroll, 1)

        self.lbl_title = QLabel("Select a package")
        self.lbl_title.setObjectName("detailTitle")
        self.lbl_meta = QLabel("")
        self.lbl_meta.setObjectName("detailMeta")
        self.lbl_path = QLabel("")
        self.lbl_path.setObjectName("detailPath")
        lay.addWidget(self.lbl_title)
        lay.addWidget(self.lbl_meta)
        lay.addWidget(self.lbl_path)

        lay.addSpacing(5)
        sec1 = QLabel("TEXTURE INVENTORY")
        sec1.setObjectName("section")
        lay.addWidget(sec1)
        self.chips_host = QWidget()
        self.chips = QGridLayout(self.chips_host)
        self.chips.setContentsMargins(0, 0, 0, 0)
        self.chips.setHorizontalSpacing(8)
        self.chips.setVerticalSpacing(6)
        lay.addWidget(self.chips_host)
        self.lbl_formats = QLabel("")
        self.lbl_formats.setObjectName("hint")
        lay.addWidget(self.lbl_formats)

        line = QFrame()
        line.setObjectName("hline")
        lay.addSpacing(2)
        lay.addWidget(line)
        lay.addSpacing(2)

        head2 = QHBoxLayout()
        head2.setSpacing(6)
        sec2 = QLabel("SETTINGS")
        sec2.setObjectName("section")
        head2.addWidget(sec2)
        head2.addStretch(1)
        self.chk_verify = QCheckBox("Verify result")
        self.chk_verify.setChecked(True)
        self.chk_verify.setToolTip("Decode the resized textures and compare them with the original, check the container "
                                   "structure and hash every non-texture file. Adds some time on large packages.")
        head2.addWidget(self.chk_verify)
        lay.addLayout(head2)
        grid = QGridLayout()
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(3)
        l1 = QLabel("Max texture size")
        l1.setObjectName("hint")
        self.combo_cap = QComboBox()
        for c in CAPS:
            self.combo_cap.addItem(f"{c} px  ({cap_label(c)})", c)
        self.combo_cap.setCurrentIndex(CAPS.index(1024))
        self.combo_cap.setMinimumHeight(32)
        self.combo_cap.setToolTip("Largest texture dimension after optimizing. Textures are never shrunk below "
                                  f"{optimizer.MIN_CAP} px, and smaller textures are left as they are.")
        l2 = QLabel("Resampling filter")
        l2.setObjectName("hint")
        self.combo_filter = QComboBox()
        for f in FILTERS:
            self.combo_filter.addItem(FILTER_LABELS[f], f)
        self.combo_filter.setMinimumHeight(32)
        self.combo_filter.setToolTip(
            "Resampling filter used when downscaling.\n"
            "Auto: LANCZOS for exact power-of-two downscales (2K→1K, 4K→1K, 8K→1K …) and BOX "
            "(area average) when a texture needs a fractional / non-power-of-two ratio.\n"
            "Pick a filter to force it for every texture of this package.")
        grid.addWidget(l1, 0, 0)
        grid.addWidget(l2, 0, 1)
        grid.addWidget(self.combo_cap, 1, 0)
        grid.addWidget(self.combo_filter, 1, 1)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)

        # aircraft only: include cockpit/display textures at their own size
        self.chk_cockpit = QCheckBox("Include cockpit textures")
        self.chk_cockpit.setToolTip(
            "Aircraft packages: by default cockpit / virtual-cockpit / display textures are protected — kept "
            f"untouched when already ≤ {optimizer.COCKPIT_CAP} px (larger ones are reduced to {optimizer.COCKPIT_CAP} px).\n"
            "Tick to downscale them as well, to the size chosen on the right (independent of the max texture size).")
        self.combo_cockpit = QComboBox()
        for c in COCKPIT_CAPS:
            self.combo_cockpit.addItem(cap_label(c), c)
        self.combo_cockpit.setCurrentIndex(COCKPIT_CAPS.index(COCKPIT_CAP_DEFAULT))
        self.combo_cockpit.setMinimumHeight(32)
        self.combo_cockpit.setToolTip(
            "Maximum size for cockpit/display textures when they are included. "
            f"Never below {optimizer.MIN_CAP} px; textures already at or below this size stay untouched.")
        grid.addWidget(self.chk_cockpit, 2, 0)
        grid.addWidget(self.combo_cockpit, 2, 1)
        self.chk_cockpit.setVisible(False)
        self.combo_cockpit.setVisible(False)
        lay.addLayout(grid)

        self.lbl_plan = QLabel("—")
        self.lbl_plan.setObjectName("planBox")
        self.lbl_plan.setMinimumHeight(32)
        self.lbl_plan.setWordWrap(True)
        self.lbl_plan.setTextInteractionFlags(Qt.TextSelectableByMouse)
        lay.addWidget(self.lbl_plan)
        lay.addStretch(1)

        # pinned footer with the actions
        footer = QWidget()
        fl = QVBoxLayout(footer)
        fl.setContentsMargins(20, 8, 20, 12)
        fl.setSpacing(6)
        self.btn_primary = QPushButton("Optimize package")
        self.btn_primary.setObjectName("primary")
        self.btn_primary.setCursor(Qt.PointingHandCursor)
        self.btn_primary.setMinimumHeight(42)
        fl.addWidget(self.btn_primary)
        row = QHBoxLayout()
        row.setSpacing(8)
        self.btn_restore = QPushButton("Restore original")
        self.btn_restore.setCursor(Qt.PointingHandCursor)
        self.btn_restore.setMinimumHeight(32)
        self.btn_delete = QPushButton("Delete backup")
        self.btn_delete.setObjectName("danger")
        self.btn_delete.setCursor(Qt.PointingHandCursor)
        self.btn_delete.setMinimumHeight(32)
        row.addWidget(self.btn_restore)
        row.addWidget(self.btn_delete)
        fl.addLayout(row)
        self.lbl_hint = QLabel("Close MSFS 2024 before optimizing or restoring.")
        self.lbl_hint.setObjectName("hint")
        self.lbl_hint.setWordWrap(True)
        fl.addWidget(self.lbl_hint)
        outer.addWidget(footer)

        self.combo_cap.currentIndexChanged.connect(self._on_settings)
        self.combo_filter.currentIndexChanged.connect(self._on_settings)
        self.combo_cockpit.currentIndexChanged.connect(self._on_settings)
        self.chk_verify.toggled.connect(self._on_settings)
        self.chk_cockpit.toggled.connect(self._on_cockpit_toggled)
        self.btn_primary.clicked.connect(self._on_primary)
        self.btn_restore.clicked.connect(self._on_restore)
        self.btn_delete.clicked.connect(self._on_delete)
        self._set_enabled(False)

    # ------------------------------------------------------------- helpers --
    def _set_enabled(self, on: bool) -> None:
        has = on and self.current is not None and bool(self.current.get("textures"))
        self.combo_cap.setEnabled(has and not self._busy)
        self.combo_filter.setEnabled(has and not self._busy)
        self.combo_cockpit.setEnabled(has and not self._busy and self.chk_cockpit.isChecked())
        self.chk_cockpit.setEnabled(has and not self._busy)
        self.chk_verify.setEnabled(has and not self._busy)
        self.btn_primary.setEnabled(has and not self._busy)
        # the backup folder on disk is the single source of truth: with no backup
        # there is nothing to restore or delete, so both buttons are greyed out
        backup = (BACKUP_DIR / (self.current or {}).get("name", "")).is_dir()
        self.btn_restore.setEnabled(has and not self._busy and backup)
        self.btn_delete.setEnabled(has and not self._busy and backup)
        self.btn_restore.setToolTip("" if backup else "No backup stored for this package")
        self.btn_delete.setToolTip("" if backup else "No backup to delete")

    def _clear_chips(self) -> None:
        while self.chips.count():
            it = self.chips.takeAt(0)
            w = it.widget()
            if w is not None:
                w.deleteLater()

    @staticmethod
    def _sort_res(keys) -> list[str]:
        def key(k: str):
            w, h = k.split("x")
            return (-int(w), -int(h))
        return sorted(keys, key=key)

    def _fill_chips(self, resolutions: dict) -> None:
        self._clear_chips()
        keys = self._sort_res(resolutions.keys())
        show = keys[:6]
        cols = 3
        for i, k in enumerate(show):
            chip = QFrame()
            chip.setObjectName("chip")
            h = QHBoxLayout(chip)
            h.setContentsMargins(9, 3, 9, 3)
            h.setSpacing(6)
            a = QLabel(k.replace("x", "×"))
            a.setObjectName("chipRes")
            b = QLabel(f"×{resolutions[k]:,}")
            b.setObjectName("chipCount")
            h.addWidget(a)
            h.addWidget(b)
            h.addStretch(1)
            self.chips.addWidget(chip, i // cols, i % cols)
        for c in range(cols):
            self.chips.setColumnStretch(c, 1)
        return len(keys)

    # -------------------------------------------------------------- public --
    def show_package(self, d: dict | None, managed: dict | None) -> None:
        self.current, self.managed = d, managed
        if d is None:
            self.lbl_title.setText("Select a package")
            self.lbl_meta.setText("")
            self.lbl_path.setText("")
            self.lbl_formats.setText("")
            self._clear_chips()
            self.lbl_plan.setText("—")
            self.chk_cockpit.setVisible(False)
            self.combo_cockpit.setVisible(False)
            self._set_enabled(False)
            return
        full_title = d.get("title") or d.get("name", "")
        self.lbl_title.setToolTip(full_title)
        self.lbl_title.setText(self.lbl_title.fontMetrics().elidedText(full_title, Qt.ElideRight, 336))
        bits = [b for b in (d.get("creator") or "", f"version {d['version']}" if d.get("version") else "",
                            (d.get("content_type") or "").capitalize()) if b]
        self.lbl_meta.setText("  ·  ".join(bits))
        self.lbl_path.setText(short_path(d.get("path", ""), 58))
        self.lbl_path.setToolTip(d.get("path", ""))
        nres = self._fill_chips(d.get("resolutions", {}))
        kinds = []
        if d.get("dds"):
            kinds.append(f"{d['dds']:,} DDS")
        if d.get("ktx2"):
            kinds.append(f"{d['ktx2']:,} KTX2")
        self._container_text = " + ".join(kinds) if kinds else "No texture files in this package."
        if kinds and nres > 6:
            self._container_text += f"  ·  top 6 of {nres} resolutions"
        if kinds and d.get("inventory_source") == "backup":
            self._container_text += "  ·  original inventory"
        is_aircraft = bool(d.get("aircraft"))
        self.chk_cockpit.setVisible(is_aircraft)
        self.combo_cockpit.setVisible(is_aircraft)
        if is_aircraft:
            # restore the cockpit choices of a managed package (re-optimize)
            ck_managed = (managed or {}).get("cockpit_cap")
            self.chk_cockpit.blockSignals(True)
            self.combo_cockpit.blockSignals(True)
            self.chk_cockpit.setChecked(bool(ck_managed))
            idx = COCKPIT_CAPS.index(COCKPIT_CAP_DEFAULT)
            if ck_managed:
                try:
                    idx = COCKPIT_CAPS.index(int(ck_managed))
                except ValueError:
                    idx = COCKPIT_CAPS.index(COCKPIT_CAP_DEFAULT)
            self.combo_cockpit.setCurrentIndex(idx)
            self.chk_cockpit.blockSignals(False)
            self.combo_cockpit.blockSignals(False)
        else:
            self.chk_cockpit.blockSignals(True)
            self.chk_cockpit.setChecked(False)
            self.chk_cockpit.blockSignals(False)
        self._container_text += self._cockpit_suffix()
        self._refresh_formats_line()
        if d.get("textures"):
            idx = CAPS.index(1024)
            self.combo_cap.blockSignals(True)
            if managed:
                try:
                    idx = CAPS.index(int(managed.get("cap", 1024)))
                except ValueError:
                    idx = CAPS.index(1024)
            self.combo_cap.setCurrentIndex(idx)
            self.combo_cap.blockSignals(False)
            self.combo_filter.blockSignals(True)
            idx_f = self.combo_filter.findData(managed["filter"]) if managed else 0   # default: AUTO
            self.combo_filter.setCurrentIndex(idx_f if idx_f >= 0 else 0)
            self.combo_filter.blockSignals(False)
        self.btn_primary.setText("Optimize package")
        self.lbl_plan.setText("Calculating…")
        self.lbl_plan.setToolTip("")
        self._set_enabled(True)

    def cockpit_cap(self) -> int:
        """Cockpit cap chosen in the UI; 0 = cockpit textures not included (protected)."""
        if self.current is None or not self.current.get("aircraft") or not self.chk_cockpit.isChecked():
            return 0
        return int(self.combo_cockpit.currentData())

    def _cockpit_suffix(self) -> str:
        if not (self.current and self.current.get("aircraft") and self.current.get("textures")):
            return ""
        if self.chk_cockpit.isChecked():
            return f"  ·  cockpit textures included at {cap_label(self.cockpit_cap())}"
        return f"  ·  cockpit textures protected (≤ {cap_label(optimizer.COCKPIT_CAP)} kept)"

    def set_plan(self, plan: dict) -> None:
        if plan.get("error"):
            self.lbl_plan.setText("Could not read this package: " + plan["error"])
            return
        resized = plan.get("resized", 0)
        tex = plan.get("textures", 0)
        before, est = plan.get("tex_bytes", 0), plan.get("est_bytes", 0)
        ck_cap = plan.get("cockpit_cap") or optimizer.COCKPIT_CAP
        if plan.get("error"):
            self.lbl_plan.setText("Unreadable package: " + str(plan["error"])[:80])
        elif resized and before:
            pct = (1 - est / before) * 100
            cock = plan.get("cockpit", 0)
            prot = plan.get("protected", 0)
            text = (f"<b>{resized:,}</b> resized" + (f"  ·  {cock} cockpit→{cap_label(ck_cap)}" if cock else "")
                    + (f"  ·  {prot} kept" if prot else "")
                    + f"  ·  {fmt_bytes(before)} → {fmt_bytes(est)}  (−{pct:.0f}%)")
            self.lbl_plan.setText(text)
            tip = (f"{resized:,} of {tex:,} textures will be resized at {self.combo_cap.currentText()}; "
                   f"texture data {fmt_bytes(before)} → {fmt_bytes(est)}. Textures are never shrunk below "
                   f"{optimizer.MIN_CAP} px.")
            if plan.get("aircraft"):
                if plan.get("cockpit_included"):
                    tip += (f"\nCockpit / virtual-cockpit / display textures are included and capped at {ck_cap} px: "
                            f"{cock} above {ck_cap} px will be reduced to {ck_cap} px, {prot} already at or below "
                            f"stay untouched.")
                else:
                    tip += (f"\nCockpit / virtual-cockpit / display textures are protected: {prot} at or below "
                            f"{ck_cap} px stay untouched, {cock} larger ones are reduced to {ck_cap} px. "
                            f"Tick “Include cockpit textures” to downscale them to the size on the right.")
            self.lbl_plan.setToolTip(tip)
        elif plan.get("size_note"):
            self.lbl_plan.setText(plan["size_note"])
            self.lbl_plan.setToolTip(plan["size_note"])
        else:
            self.lbl_plan.setText(f"Nothing to resize — all {tex:,} textures are already at or below the limit.")
            self.lbl_plan.setToolTip("")
        self._update_buttons(plan)

    def _refresh_formats_line(self) -> None:
        text = self._container_text
        if self.current and self.current.get("textures"):
            name = self.current["name"]
            backup = (BACKUP_DIR / name).is_dir()
            if self.managed:
                if backup:
                    text += f"  ·  backup {fmt_bytes(dir_stats(BACKUP_DIR / name)[1])}"
                else:
                    text += "  ·  backup deleted, cannot restore"
            elif backup:
                text += "  ·  existing backup found"
        elided = self.lbl_formats.fontMetrics().elidedText(text, Qt.ElideRight, 352)
        self.lbl_formats.setText(elided)
        self.lbl_formats.setToolTip(text)

    def _update_buttons(self, plan: dict | None = None) -> None:
        if not self.current:
            return
        cap = self.combo_cap.currentData()
        if self.managed:
            if plan is not None and plan.get("resized", 1) == 0:
                self.btn_primary.setText(f"Already at {cap_label(cap)} — nothing to do")
                self.btn_primary.setEnabled(False)
            else:
                ck = self.cockpit_cap()
                self.btn_primary.setText(f"Re-optimize at {cap_label(cap)}"
                                         + (f"  ·  cockpit {cap_label(ck)}" if ck else ""))
                self.btn_primary.setEnabled(not self._busy and bool(self.current.get("textures")))
        else:
            self.btn_primary.setText("Optimize package")
            self.btn_primary.setEnabled(not self._busy and bool(self.current.get("textures")))
        self._refresh_formats_line()

    def set_busy(self, busy: bool) -> None:
        self._busy = busy
        self._set_enabled(True)

    def set_sim_running(self, running: bool) -> None:
        self.lbl_hint.setObjectName("hintWarn" if running else "hint")
        self.lbl_hint.setText("MSFS 2024 is running — close the simulator before optimizing or restoring."
                              if running else "Close MSFS 2024 before optimizing or restoring.")
        repolish(self.lbl_hint)

    def _on_cockpit_toggled(self, _checked: bool) -> None:
        self._set_enabled(True)
        text = self._container_text.split("  ·  aircraft profile")[0].split("  ·  cockpit textures")[0]
        self._container_text = text + self._cockpit_suffix()
        self._refresh_formats_line()
        self._on_settings()

    def _on_settings(self) -> None:
        if self.current is not None and not self._busy:
            self.settings_changed.emit()

    def _on_primary(self) -> None:
        if self.current:
            self.optimize_requested.emit(self.current["name"], int(self.combo_cap.currentData()),
                                         str(self.combo_filter.currentData()), self.chk_verify.isChecked(),
                                         self.cockpit_cap())

    def _on_restore(self) -> None:
        if self.current:
            self.restore_requested.emit(self.current["name"])

    def _on_delete(self) -> None:
        if self.current:
            self.delete_backup_requested.emit(self.current["name"])


# --------------------------------------------------------------------------- #
# Main window
# --------------------------------------------------------------------------- #

class MainWindow(QMainWindow):
    scan_finished = Signal()

    def __init__(self, community_override: str | None = None, auto_check_updates: bool = True):
        super().__init__()
        self.setWindowTitle(f"Scenery Optimizer {APP_VERSION} — MSFS 2024")
        self.resize(1300, 920)
        self.setMinimumSize(1140, 760)

        self.state = load_state()
        if community_override:
            self.state["community_override"] = community_override
        self.store: dict[str, dict] = {}
        self.rows: dict[str, PackageRow] = {}
        self.selected: str | None = None
        self.current_job: JobWorker | None = None
        self.scan_worker: ScanWorker | None = None
        self.plan_worker: PlanWorker | None = None
        self.plan_token = 0
        self._threads: list[QThread] = []
        self._sim_running = False
        # auto-update state
        self._update_info: dict | None = None
        self._update_worker: UpdateCheckWorker | None = None
        self._update_dl: UpdateDownloadWorker | None = None
        self._update_busy: str | None = None      # "check" | "download" | None
        self._staged_update: Path | None = None
        self._update_announced = False

        self._build_ui()
        self._load_icon()
        self.refresh_stats()
        self.start_scan()

        self.sim_timer = QTimer(self)
        self.sim_timer.timeout.connect(self._check_sim)
        self.sim_timer.start(3000)
        self._check_sim()

        # silent update check shortly after start-up
        self.update_timer = QTimer(self)
        self.update_timer.setSingleShot(True)
        self.update_timer.timeout.connect(lambda: self.check_updates(manual=False))
        if auto_check_updates:
            self.update_timer.start(2500)

    # ------------------------------------------------------------------ ui --
    def _build_ui(self) -> None:
        root = QWidget()
        root.setObjectName("root")
        self.setCentralWidget(root)
        outer = QVBoxLayout(root)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        # header
        header = QFrame()
        header.setObjectName("header")
        header.setFixedHeight(64)
        hl = QHBoxLayout(header)
        hl.setContentsMargins(22, 0, 22, 0)
        hl.setSpacing(12)
        logo = QLabel("SO")
        logo.setObjectName("logo")
        logo.setFixedSize(38, 38)
        logo.setAlignment(Qt.AlignCenter)
        hl.addWidget(logo)
        tv = QVBoxLayout()
        tv.setSpacing(0)
        t = QLabel("Scenery Optimizer")
        t.setObjectName("appTitle")
        sub = QLabel(f"Texture downscaling for MSFS 2024 community packages  ·  v{APP_VERSION}")
        sub.setObjectName("appSub")
        tv.addWidget(t)
        tv.addWidget(sub)
        hl.addLayout(tv)
        hl.addStretch(1)
        self.sim_pill = QLabel("●  MSFS is running")
        self.sim_pill.setObjectName("simPill")
        self.sim_pill.setVisible(False)
        hl.addWidget(self.sim_pill)
        self.path_chip = QLabel("")
        self.path_chip.setObjectName("pathChip")
        hl.addWidget(self.path_chip)
        self.btn_change = QPushButton("Change folder")
        self.btn_change.setCursor(Qt.PointingHandCursor)
        self.btn_change.clicked.connect(self.change_folder)
        self.btn_refresh = QPushButton("Refresh")
        self.btn_refresh.setCursor(Qt.PointingHandCursor)
        self.btn_refresh.clicked.connect(self.start_scan)
        hl.addWidget(self.btn_change)
        hl.addWidget(self.btn_refresh)
        self.btn_update = QPushButton("Check updates")
        self.btn_update.setObjectName("updateBtn")
        self.btn_update.setCursor(Qt.PointingHandCursor)
        self.btn_update.setToolTip(self._idle_tooltip())
        self.btn_update.clicked.connect(self.on_update_clicked)
        hl.addWidget(self.btn_update)
        outer.addWidget(header)

        # content
        content = QWidget()
        cl = QVBoxLayout(content)
        cl.setContentsMargins(22, 18, 22, 18)
        cl.setSpacing(14)
        outer.addWidget(content, 1)

        # stat cards
        cards = QHBoxLayout()
        cards.setSpacing(14)
        self.card_pkgs = StatCard("Packages")
        self.card_tex = StatCard("Texture data")
        self.card_save = StatCard("Potential saving at 1K")
        self.card_back = StatCard("Backups")
        for c in (self.card_pkgs, self.card_tex, self.card_save, self.card_back):
            cards.addWidget(c, 1)
        self.btn_delete_all = QPushButton("Delete all backups")
        self.btn_delete_all.setObjectName("linkDanger")
        self.btn_delete_all.setCursor(Qt.PointingHandCursor)
        self.btn_delete_all.setToolTip("Delete every stored backup. Optimized packages stay installed but can no "
                                       "longer be restored to their originals.")
        self.btn_delete_all.clicked.connect(self.on_delete_all_requested)
        self.btn_delete_all.setEnabled(False)
        self.card_back.lay.addWidget(self.btn_delete_all, 0, Qt.AlignLeft)
        cl.addLayout(cards)

        # main split
        split = QHBoxLayout()
        split.setSpacing(14)
        cl.addLayout(split, 1)

        # left: package list
        left = QFrame()
        left.setObjectName("panel")
        ll = QVBoxLayout(left)
        ll.setContentsMargins(14, 14, 10, 12)
        ll.setSpacing(10)
        head = QHBoxLayout()
        head.setContentsMargins(4, 0, 4, 0)
        pt = QLabel("Packages")
        pt.setObjectName("panelTitle")
        self.lbl_count = QLabel("")
        self.lbl_count.setObjectName("hint")
        head.addWidget(pt)
        head.addStretch(1)
        head.addWidget(self.lbl_count)
        ll.addLayout(head)
        # filters: package type + optimization status
        frow = QHBoxLayout()
        frow.setContentsMargins(4, 0, 4, 0)
        frow.setSpacing(8)
        self.combo_type = QComboBox()
        self.combo_type.addItem("All types", "all")
        for k in PKG_KINDS:
            self.combo_type.addItem(KIND_LABELS[k], k)
        self.combo_type.setToolTip("Show only one kind of package: scenery, aircraft, liveries or other add-ons.")
        self.combo_status = QComboBox()
        for key, label in STATUS_FILTERS:
            self.combo_status.addItem(label, key)
        self.combo_status.setToolTip("Show all packages, only the optimized ones, or only those not optimized yet.")
        self.combo_type.currentIndexChanged.connect(self.apply_filter)
        self.combo_status.currentIndexChanged.connect(self.apply_filter)
        frow.addWidget(self.combo_type, 1)
        frow.addWidget(self.combo_status, 1)
        ll.addLayout(frow)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.list_host = QWidget()
        self.list_lay = QVBoxLayout(self.list_host)
        self.list_lay.setContentsMargins(0, 0, 6, 10)
        self.list_lay.setSpacing(8)
        self.list_lay.addStretch(1)
        self.scroll.setWidget(self.list_host)
        ll.addWidget(self.scroll, 1)
        split.addWidget(left, 2)

        # right: details
        self.detail = DetailPanel()
        self.detail.optimize_requested.connect(self.on_optimize_requested)
        self.detail.restore_requested.connect(self.on_restore_requested)
        self.detail.delete_backup_requested.connect(self.on_delete_requested)
        self.detail.settings_changed.connect(self.request_plan)
        split.addWidget(self.detail, 1)

        # bottom: activity
        bottom = QFrame()
        bottom.setObjectName("panel")
        bl = QVBoxLayout(bottom)
        bl.setContentsMargins(16, 12, 16, 12)
        bl.setSpacing(8)
        bh = QHBoxLayout()
        at = QLabel("ACTIVITY")
        at.setObjectName("section")
        bh.addWidget(at)
        bh.addSpacing(10)
        self.lbl_status = QLabel("Starting…")
        self.lbl_status.setObjectName("status")
        bh.addWidget(self.lbl_status, 1)
        self.progress = QProgressBar()
        self.progress.setFixedWidth(240)
        self.progress.setTextVisible(False)
        self.progress.setRange(0, 0)
        self.progress.setVisible(False)
        bh.addWidget(self.progress)
        bl.addLayout(bh)
        self.log = QPlainTextEdit()
        self.log.setObjectName("log")
        self.log.setReadOnly(True)
        self.log.setFixedHeight(56)
        self.log.setMaximumBlockCount(2000)
        bl.addWidget(self.log)
        cl.addWidget(bottom)

    def _load_icon(self) -> None:
        pm = QPixmap(64, 64)
        pm.fill(Qt.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.Antialiasing)
        from PySide6.QtGui import QLinearGradient
        g = QLinearGradient(0, 0, 64, 64)
        g.setColorAt(0, QColor("#4D8DFF"))
        g.setColorAt(1, QColor("#7C5CFF"))
        p.setBrush(g)
        p.setPen(Qt.NoPen)
        p.drawRoundedRect(2, 2, 60, 60, 16, 16)
        p.setPen(QColor("#FFFFFF"))
        f = QFont("Segoe UI", 22)
        f.setBold(True)
        p.setFont(f)
        p.drawText(pm.rect(), Qt.AlignCenter, "SO")
        p.end()
        self.setWindowIcon(pm)

    # ------------------------------------------------------------- scanning --
    def community_roots(self) -> tuple[list[Path], Path | None]:
        override = self.state.get("community_override")
        primary = Path(override) if override else find_default_community()
        roots: list[Path] = []
        if primary and primary.exists():
            roots.append(primary)
            sibling = primary.parent / "Community2024"
            if sibling.exists() and sibling != primary and not any(sibling.samefile(r) for r in roots):
                roots.append(sibling)
        return roots, primary

    def start_scan(self) -> None:
        if self.current_job is not None:
            return
        if self.scan_worker is not None and self.scan_worker.isRunning():
            return
        roots, primary = self.community_roots()
        self.path_chip.setText(short_path(str(primary), 44) if primary else "Community folder not found")
        self.path_chip.setToolTip(str(primary or ""))
        # reset list
        self.store.clear()
        self.rows.clear()
        self.selected = None
        while self.list_lay.count() > 1:
            it = self.list_lay.takeAt(0)
            w = it.widget()
            if w is not None:
                w.deleteLater()
        self.detail.show_package(None, None)
        self.lbl_count.setText("")
        if not roots:
            self.set_status("Community folder not found — use “Change folder”", warn=True)
            self.scan_finished.emit()
            return
        pkgs: list[Path] = []
        for r in roots:
            try:
                for d in sorted(r.iterdir(), key=lambda p: p.name.lower()):
                    if d.is_dir() and (d / "manifest.json").exists():
                        pkgs.append(d)
            except OSError:
                pass
        self.log.appendPlainText(f"Scanning {len(pkgs)} package(s) in {primary} …")
        self.set_status("Scanning packages…", busy=True)
        self.btn_change.setEnabled(False)
        self.btn_refresh.setEnabled(False)
        worker = ScanWorker(pkgs)
        worker.pkg_ready.connect(self.on_pkg_scanned)
        worker.all_done.connect(self.on_scan_done)
        self.scan_worker = worker
        worker.start()

    def on_pkg_scanned(self, d: dict) -> None:
        if "error" in d and "textures" not in d:
            d.update({"textures": 0, "dds": 0, "ktx2": 0, "tex_bytes": 0, "pkg_bytes": 0,
                      "est_bytes_1024": 0, "resolutions": {}, "files": 0})
        name = d["name"]
        self.store[name] = d
        row = PackageRow(name)
        row.update_data(d, self.state["packages"].get(name) if d.get("textures") else None)
        row.clicked.connect(self.select)
        # insert sorted by package size (largest first), keep the stretch at the end
        ordered = sorted(self.store.values(), key=lambda x: -x.get("pkg_bytes", 0))
        idx = [o["name"] for o in ordered].index(name)
        self.list_lay.insertWidget(idx, row)
        self.rows[name] = row
        self.apply_filter()
        self.refresh_stats()

    def on_scan_done(self) -> None:
        self.btn_change.setEnabled(True)
        self.btn_refresh.setEnabled(True)
        self.adopt_backups()
        # refresh rows with managed state
        for name, row in self.rows.items():
            row.update_data(self.store[name], self.state["packages"].get(name) if self.store[name].get("textures") else None)
        self.apply_filter()
        self.refresh_stats()
        self.set_status(f"Ready  ·  {len(self.store)} packages", busy=False)
        self.log.appendPlainText(f"Scan complete: {len(self.store)} packages, "
                                 f"{len(self.state['packages'])} optimized.")
        vis = self._visible_names()
        if vis:
            # default selection: first optimized package, else first package
            choice = next((n for n in vis if n in self.state["packages"]), vis[0])
            self.select(choice)
        self.scan_finished.emit()
        QTimer.singleShot(0, self.refresh_stats)   # worker may still be finishing → re-enable backup actions

    # ------------------------------------------------------------- filtering --
    def _row_visible(self, name: str) -> bool:
        d = self.store.get(name)
        if not d:
            return False
        tf = self.combo_type.currentData()
        if tf and tf != "all" and package_kind(d) != tf:
            return False
        sf = self.combo_status.currentData()
        if sf and sf != "all":
            opt = name in self.state["packages"] and bool(d.get("textures"))
            if sf == "optimized" and not opt:
                return False
            if sf == "original" and opt:
                return False
        return True

    def _visible_names(self) -> list[str]:
        return sorted((n for n in self.store if self._row_visible(n)),
                      key=lambda n: -self.store[n].get("pkg_bytes", 0))

    def apply_filter(self, *_args) -> None:
        if not hasattr(self, "combo_type") or not hasattr(self, "rows"):
            return
        shown = 0
        for name, row in self.rows.items():
            vis = self._row_visible(name)
            row.setVisible(vis)
            if vis:
                shown += 1
        total = len(self.rows)
        active = (self.combo_type.currentData() != "all" or self.combo_status.currentData() != "all")
        if total == 0:
            self.lbl_count.setText("")
        elif active or shown != total:
            self.lbl_count.setText(f"{shown} of {total}")
        else:
            self.lbl_count.setText(f"{total} found")
        # keep the selection on a visible row
        if self.current_job is None and self.rows:
            if self.selected and self._row_visible(self.selected):
                return
            vis = self._visible_names()
            if vis:
                self.select(vis[0])
            else:
                self.selected = None
                for row in self.rows.values():
                    row.set_selected(False)
                self.detail.show_package(None, None)

    def adopt_backups(self) -> None:
        """Register backups that exist on disk but are not yet tracked in state."""
        if not BACKUP_DIR.exists():
            return
        changed = False
        for b in sorted(BACKUP_DIR.iterdir()):
            if b.is_dir() and b.name in self.store and b.name not in self.state["packages"]:
                self.state["packages"][b.name] = {"cap": 1024, "filter": "LANCZOS", "backup": True,
                                                  "optimized_at": None, "adopted": True}
                changed = True
        if changed:
            save_state(self.state)

    # ------------------------------------------------------------- selection --
    def select(self, name: str) -> None:
        if name not in self.store:
            return
        if self.current_job is not None:
            return
        self.selected = name
        for n, row in self.rows.items():
            row.set_selected(n == name)
        if name in self.rows:
            self.scroll.ensureWidgetVisible(self.rows[name], 0, 30)
        d = self.store[name]
        managed = self.state["packages"].get(name) if d.get("textures") else None
        self.detail.show_package(d, managed)
        self.request_plan()

    def request_plan(self) -> None:
        if not self.selected or self.current_job is not None:
            return
        d = self.store.get(self.selected)
        if not d or not d.get("textures"):
            return
        cap = int(self.detail.combo_cap.currentData())
        src = BACKUP_DIR / self.selected if (BACKUP_DIR / self.selected).exists() else Path(d["path"])
        self.plan_token += 1
        token = self.plan_token
        self.detail.lbl_plan.setText("Calculating…")
        worker = PlanWorker(token, src, cap, optimizer.is_aircraft_package(src), self.detail.cockpit_cap(), self)
        worker.planned.connect(self.on_planned)
        self.plan_worker = worker
        worker.start()

    def on_planned(self, token: int, plan: dict) -> None:
        if token != self.plan_token or self.current_job is not None:
            return
        self.detail.set_plan(plan)

    # ----------------------------------------------------------------- stats --
    def _scan_busy(self) -> bool:
        return self.scan_worker is not None and self.scan_worker.isRunning()

    def refresh_stats(self) -> None:
        pk = list(self.store.values())
        n = len(pk)
        opt = sum(1 for p in pk if p["name"] in self.state["packages"] and p.get("textures"))
        self.card_pkgs.set(f"{n}", f"{opt} optimized  ·  {n - opt} original")
        total_tex = sum(p.get("tex_bytes", 0) for p in pk)
        ntex = sum(p.get("textures", 0) for p in pk)
        self.card_tex.set(fmt_bytes(total_tex), f"across {ntex:,} texture files")
        potential = sum(max(0, p.get("tex_bytes", 0) - p.get("est_bytes_1024", 0))
                        for p in pk if p["name"] not in self.state["packages"])
        self.card_save.set(fmt_bytes(potential), "if all originals are optimized at 1024")
        nb, bsize = backup_stats()
        self.card_back.set(fmt_bytes(bsize), f"{nb} original package(s) stored")
        self.btn_delete_all.setEnabled(nb > 0 and self.current_job is None and not self._scan_busy())

    # ------------------------------------------------------------- job start --
    def on_optimize_requested(self, name: str, cap: int, flt: str, do_verify: bool, cockpit_cap: int = 0) -> None:
        d = self.store.get(name)
        if not d or self.current_job is not None:
            return
        if self._sim_running:
            QMessageBox.warning(self, "MSFS is running", "Close Microsoft Flight Simulator 2024 before optimizing a package.")
            return
        managed = self.state["packages"].get(name)
        backup_exists = (BACKUP_DIR / name).exists()
        src = BACKUP_DIR / name if backup_exists else Path(d["path"])
        protect = optimizer.is_aircraft_package(src)
        ck_arg = (int(cockpit_cap) or None) if protect else None
        ck_cap = optimizer.effective_cockpit_cap(ck_arg)
        items, _ = optimizer.build_inventory(src, cap, None, optimizer.MIN_CAP, protect=protect, cockpit_cap=ck_arg)
        resized = sum(1 for i in items if i.action in ("resize", "cockpit"))
        cockpit = sum(1 for i in items if i.action == "cockpit")
        protected = sum(1 for i in items if i.action == "protected")
        if not resized:
            QMessageBox.information(self, "Nothing to do",
                                    f"All textures are already at or below {cap_label(cap)}"
                                    + (f" (cockpit: {cap_label(ck_cap)})" if protect else "") + ".")
            return
        before = sum(i.info.size for i in items)
        after = sum((i.est_size if i.action in ("resize", "cockpit") else i.info.size) for i in items)
        orig_pkg = dir_stats(src)[1]
        est_pkg = orig_pkg - before + after
        act = "Re-optimize" if managed else "Optimize"
        prot_line = ""
        if protect and ck_arg:
            prot_line = (f"• Cockpit textures included: {cockpit} cockpit/display textures above {cap_label(ck_cap)} "
                         f"will be reduced to {cap_label(ck_cap)}, {protected} already ≤ {cap_label(ck_cap)} stay untouched\n")
        elif protect:
            prot_line = (f"• Cockpit protection: {protected} cockpit/display textures at or below {cap_label(ck_cap)} stay "
                         f"untouched, {cockpit} larger ones are reduced to {cap_label(ck_cap)}\n")
        ck_note = "" if not protect else (
            f"  ·  cockpit → {cap_label(ck_cap)}" if ck_arg else f"  ·  cockpit protected ({cap_label(ck_cap)})")
        text = (f"{act} <b>{d.get('title') or name}</b> at <b>{cap_label(cap)}</b>{ck_note}?\n\n"
                f"• {resized:,} of {len(items):,} textures will be resized (never below {optimizer.MIN_CAP} px)\n"
                + prot_line +
                f"• Package size: {fmt_bytes(orig_pkg)} → about {fmt_bytes(est_pkg)}\n"
                f"• The original is backed up first; the result is verified before installing.\n\n"
                f"MSFS 2024 must be closed.")
        box = QMessageBox(self)
        box.setWindowTitle(f"{act} package")
        box.setTextFormat(Qt.RichText)
        box.setText(text)
        box.setIcon(QMessageBox.Question)
        ok_btn = box.addButton(f"{act}", QMessageBox.AcceptRole)
        box.addButton("Cancel", QMessageBox.RejectRole)
        box.exec()
        if box.clickedButton() is not ok_btn:
            return
        self.run_job(JobWorker("optimize", name, Path(d["path"]), cap=cap, filter_name=flt, do_verify=do_verify,
                               cockpit_cap=int(cockpit_cap or 0)))

    def on_restore_requested(self, name: str) -> None:
        if self.current_job is not None:
            return
        if self._sim_running:
            QMessageBox.warning(self, "MSFS is running", "Close Microsoft Flight Simulator 2024 before restoring a package.")
            return
        r = QMessageBox.question(self, "Restore original",
                                 f"Restore the original <b>{name}</b> from backup?\n\n"
                                 "The optimized package in Community will be replaced by the backup and the backup folder removed.",
                                 QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if r != QMessageBox.Yes:
            return
        self.run_job(JobWorker("restore", name, Path(self.store[name]["path"])))

    def on_delete_requested(self, name: str) -> None:
        if self.current_job is not None:
            return
        r = QMessageBox.question(self, "Delete backup",
                                 f"Delete the backup of <b>{name}</b>?\n\n"
                                 "The optimized package stays installed, but it can no longer be restored.",
                                 QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if r != QMessageBox.Yes:
            return
        self.run_job(JobWorker("delete_backup", name, Path(self.store[name]["path"])))

    def on_delete_all_requested(self) -> None:
        if self.current_job is not None or self._scan_busy():
            return
        dirs = [p for p in sorted(BACKUP_DIR.iterdir()) if p.is_dir()] if BACKUP_DIR.exists() else []
        if not dirs:
            self.refresh_stats()
            return
        total = sum(dir_stats(p)[1] for p in dirs)
        box = QMessageBox(self)
        box.setWindowTitle("Delete all backups")
        box.setIcon(QMessageBox.Warning)
        box.setTextFormat(Qt.RichText)
        box.setText(f"Delete all <b>{len(dirs)}</b> stored backup(s)?<br><br>"
                    f"This frees <b>{fmt_bytes(total)}</b> of disk space.<br>"
                    "Optimized packages stay installed, but they can no longer be restored to their originals.")
        ok_btn = box.addButton("Delete all backups", QMessageBox.DestructiveRole)
        box.addButton("Cancel", QMessageBox.RejectRole)
        box.exec()
        if box.clickedButton() is not ok_btn:
            return
        self.run_job(JobWorker("delete_all_backups", "", BACKUP_DIR))

    def run_job(self, worker: JobWorker) -> None:
        self.current_job = worker
        self.detail.set_busy(True)
        self.scroll.setEnabled(False)
        self.btn_change.setEnabled(False)
        self.btn_refresh.setEnabled(False)
        self.btn_delete_all.setEnabled(False)
        self.combo_type.setEnabled(False)
        self.combo_status.setEnabled(False)
        self.log.appendPlainText("")
        worker.logline.connect(self.append_log)
        worker.progress.connect(self.on_progress)
        worker.stage.connect(self.on_stage)
        worker.done.connect(self.on_job_done)
        worker.failed.connect(self.on_job_failed)
        worker.start()

    # -------------------------------------------------------------- job slots --
    def append_log(self, s: str) -> None:
        self.log.appendPlainText(s)

    def on_stage(self, text: str) -> None:
        self.set_status(text + "…", busy=True)

    def on_progress(self, done: int, total: int) -> None:
        if total <= 0:
            self.progress.setRange(0, 0)   # busy
        else:
            self.progress.setRange(0, total)
            self.progress.setValue(done)
            self.lbl_status.setText(f"{self.lbl_status.text().split('  ·  ')[0]}  ·  {done}/{total}")

    def set_status(self, text: str, busy: bool = False, ok: bool = False, warn: bool = False) -> None:
        self.lbl_status.setText(text)
        color = "#4ADE9F" if ok else ("#FBBF24" if warn else "#9AA6BC")
        self.lbl_status.setStyleSheet(f"color: {color}; font-size: 9pt;")
        self.progress.setVisible(busy)
        if busy:
            self.progress.setRange(0, 0)

    def _finish_job(self) -> None:
        w = self.current_job
        self.current_job = None
        if w is not None:
            w.wait(2000)
            w.deleteLater()
        self.detail.set_busy(False)
        self.scroll.setEnabled(True)
        self.btn_change.setEnabled(True)
        self.btn_refresh.setEnabled(True)
        self.combo_type.setEnabled(True)
        self.combo_status.setEnabled(True)

    def on_job_done(self, res: dict) -> None:
        self._finish_job()
        act, name = res.get("action"), res.get("name")
        if act == "optimize" and not res.get("noop"):
            self.state["packages"][name] = {
                "cap": int(res["cap"]), "filter": res["filter"],
                "optimized_at": _dt.datetime.now().isoformat(timespec="seconds"),
                "backup": (BACKUP_DIR / name).exists(), "resized": res.get("resized", 0),
                "orig_bytes": res.get("orig_bytes"), "new_bytes": res.get("new_bytes"),
                "cockpit_cap": int(res.get("cockpit_cap") or 0) or None,
            }
            save_state(self.state)
            self.set_status(f"Done  ·  {name} optimized to {cap_label(int(res['cap']))}  ·  "
                            f"{fmt_bytes(res.get('new_bytes', 0))} (was {fmt_bytes(res.get('orig_bytes', 0))})", ok=True)
        elif act == "restore":
            self.state["packages"].pop(name, None)
            save_state(self.state)
            self.set_status(f"Restored  ·  original {name} is back in Community", ok=True)
        elif act == "delete_backup":
            if name in self.state["packages"]:
                self.state["packages"][name]["backup"] = False
                save_state(self.state)
            self.set_status(f"Backup deleted  ·  {name} stays optimized", ok=True)
        elif act == "delete_all_backups":
            for n, entry in self.state["packages"].items():
                if entry.get("backup"):
                    entry["backup"] = False
            save_state(self.state)
            self.set_status(f"All backups deleted  ·  {fmt_bytes(res.get('bytes', 0))} freed", ok=True)
        elif act == "optimize" and res.get("noop"):
            self.set_status("Nothing to do", ok=True)
        # refresh this package's info and stats
        if name in self.store:
            d = Path(self.store[name]["path"])
            if d.exists():
                self._refresh_one(d)
        self.refresh_stats()
        self.apply_filter()
        if self.selected and self.current_job is None:
            self.select(self.selected)

    def on_job_failed(self, msg: str) -> None:
        self._finish_job()
        self.refresh_stats()
        self.append_log("ERROR: " + msg)
        self.set_status("Failed  ·  " + msg.split(".")[0], warn=True)
        if self.selected and self.current_job is None:
            self.select(self.selected)
        QMessageBox.warning(self, "Scenery Optimizer", msg)

    def _refresh_one(self, d: Path) -> None:
        """Rescan a single package in the background and update its row."""
        worker = ScanWorker([d])
        worker.pkg_ready.connect(self._on_one_refreshed)
        worker.all_done.connect(worker.deleteLater)
        self._threads.append(worker)
        worker.start()

    def _on_one_refreshed(self, d: dict) -> None:
        name = d.get("name")
        if name not in self.store or "error" in d:
            return
        self.store[name] = d
        row = self.rows.get(name)
        if row is not None:
            row.update_data(d, self.state["packages"].get(name) if d.get("textures") else None)
        self.refresh_stats()
        self.apply_filter()

    # ---------------------------------------------------------------- misc --
    def change_folder(self) -> None:
        start = self.state.get("community_override") or str(find_default_community() or "")
        chosen = QFileDialog.getExistingDirectory(self, "Choose the Community folder", start)
        if not chosen:
            return
        self.state["community_override"] = chosen
        save_state(self.state)
        self.start_scan()

    def _check_sim(self) -> None:
        running = sim_running()
        if running != self._sim_running:
            self._sim_running = running
            self.sim_pill.setVisible(running)
            self.detail.set_sim_running(running)

    # -------------------------------------------------------------- updates --
    def _activity_free(self) -> bool:
        """True when no scan or package job owns the activity bar."""
        if self.current_job is not None:
            return False
        return not (self.scan_worker is not None and self.scan_worker.isRunning())

    def _idle_tooltip(self) -> str:
        return f"Scenery Optimizer v{APP_VERSION} — click to check GitHub for a newer release"

    def _set_update_button(self, text: str, pill: bool, enabled: bool = True) -> None:
        self.btn_update.setText(text)
        self.btn_update.setObjectName("updatePill" if pill else "updateBtn")
        self.btn_update.setEnabled(enabled)
        repolish(self.btn_update)

    def _refresh_update_button(self) -> None:
        if self._update_busy:
            return  # the running worker owns the label
        info = self._update_info
        if info is None:
            self._set_update_button("Check updates", False)
            self.btn_update.setToolTip(self._idle_tooltip())
            return
        latest = info.get("version") or ""
        if self._staged_update is not None:
            self._set_update_button(f"Restart to update to v{latest}", True)
            self.btn_update.setToolTip(
                f"Scenery Optimizer v{latest} is downloaded and ready — click to restart and finish installing.")
        else:
            self._set_update_button(f"●  Update v{latest}", True)
            self.btn_update.setToolTip(
                f"Scenery Optimizer v{latest} is available (you have v{APP_VERSION}).\n"
                f"Click to see the release notes and install.")

    def _staged_path(self, info: dict) -> Path | None:
        """The downloaded update in work\\updates, if present, complete and intact."""
        asset = info.get("asset") or {}
        if not asset.get("name"):
            return None
        p = UPDATES_DIR / asset["name"]
        try:
            if not p.is_file():
                return None
            if asset.get("size") and p.stat().st_size != int(asset["size"]):
                return None
            if asset.get("sha256") and updater.sha256_file(p) != asset["sha256"]:
                return None
        except OSError:
            return None
        return p

    def check_updates(self, manual: bool = False) -> None:
        if self._update_busy:
            return
        self._update_busy = "check"
        if manual:
            self._set_update_button("Checking…", False, enabled=False)
            self.append_log("Checking GitHub for a newer release…")
        worker = UpdateCheckWorker()
        worker.manual = manual
        worker.checked.connect(self.on_update_checked)
        worker.failed.connect(self.on_update_failed)
        self._update_worker = worker
        worker.start()

    def on_update_checked(self, info: dict) -> None:
        manual = bool(getattr(self._update_worker, "manual", False))
        self._update_busy = None
        latest = info.get("version") or ""
        if updater.is_newer(latest, APP_VERSION):
            self._update_info = info
            self._staged_update = self._staged_path(info)
            self._refresh_update_button()
            if manual or not self._update_announced:
                self.append_log(f"Update available: v{latest} (installed v{APP_VERSION}) — "
                                f"click the green update button in the top bar to install.")
                self._update_announced = True
            if manual and self._activity_free():
                self.set_status(f"Update available  ·  v{latest}", ok=True)
        else:
            self._update_info = None
            self._staged_update = None
            self._update_announced = False
            self._refresh_update_button()
            if manual:
                self.append_log(f"Scenery Optimizer v{APP_VERSION} is up to date.")
                if self._activity_free():
                    self.set_status(f"Up to date  ·  v{APP_VERSION}", ok=True)

    def on_update_failed(self, msg: str) -> None:
        manual = bool(getattr(self._update_worker, "manual", False))
        self._update_busy = None
        self._refresh_update_button()
        if manual:
            self.append_log(f"Update check failed: {msg}")
            if self._activity_free():
                self.set_status("Update check failed  ·  " + msg[:70], warn=True)

    def on_update_clicked(self) -> None:
        if self._update_busy:
            return
        if self.current_job is not None:
            QMessageBox.information(self, "Package job running",
                                    "Scenery Optimizer is busy with a package. Try the update again "
                                    "when the job has finished.")
            return
        info = self._update_info
        if info is None:
            self.check_updates(manual=True)
            return
        latest = info.get("version") or ""
        notes = (info.get("notes") or "").strip()
        if len(notes) > 1200:
            notes = notes[:1200].rstrip() + "…"
        asset = info.get("asset")
        box = QMessageBox(self)
        box.setWindowTitle("Scenery Optimizer update")
        box.setIcon(QMessageBox.Information)
        if not FROZEN or not asset:
            box.setText(f"Scenery Optimizer v{latest} is available  ·  you have v{APP_VERSION}")
            hint = ("Automatic installation works in the packaged .exe build — this opens the GitHub "
                    "release page." if not FROZEN else
                    "This release has no Windows executable attached — opening the release page.")
            box.setInformativeText((notes + "\n\n" if notes else "") + hint)
            open_btn = box.addButton("Open release page", QMessageBox.AcceptRole)
            box.addButton("Close", QMessageBox.RejectRole)
            box.exec()
            if box.clickedButton() == open_btn:
                QDesktopServices.openUrl(QUrl(info.get("page") or updater.RELEASES_PAGE))
            return
        staged = self._staged_update if self._staged_update is not None else self._staged_path(info)
        if staged is not None:
            self._staged_update = staged
            box.setText(f"Restart to finish updating to v{latest}?")
            box.setInformativeText(
                "The update has already been downloaded. The app closes, the new version replaces the "
                "current .exe and starts again." + (f"\n\n{notes}" if notes else ""))
            yes = box.addButton("Restart now", QMessageBox.AcceptRole)
            box.addButton("Later", QMessageBox.RejectRole)
            box.exec()
            if box.clickedButton() == yes:
                self.restart_to_update(staged)
            return
        size = fmt_bytes(asset.get("size") or 0)
        box.setText(f"Scenery Optimizer v{latest} is available  ·  you have v{APP_VERSION}")
        box.setInformativeText(notes or "A newer release is available on GitHub.")
        yes = box.addButton(f"Download & install ({size})", QMessageBox.AcceptRole)
        box.addButton("Later", QMessageBox.RejectRole)
        box.exec()
        if box.clickedButton() == yes:
            self.start_update_download(info)

    def start_update_download(self, info: dict) -> None:
        asset = info.get("asset") or {}
        dest = UPDATES_DIR / asset.get("name", updater.ASSET_NAME)
        UPDATES_DIR.mkdir(parents=True, exist_ok=True)
        for old in UPDATES_DIR.glob("SceneryOptimizer*"):   # leftovers of older downloads
            if old != dest:
                try:
                    old.unlink()
                except OSError:
                    pass
        self._update_busy = "download"
        self._set_update_button("Downloading…", True, enabled=False)
        self.append_log(f"Downloading Scenery Optimizer v{info.get('version')} "
                        f"({fmt_bytes(asset.get('size') or 0)})…")
        if self._activity_free():
            self.set_status(f"Downloading update v{info.get('version')}…", busy=True)
        worker = UpdateDownloadWorker(asset, dest)
        worker.progress.connect(self.on_update_progress)
        worker.downloaded.connect(self.on_update_downloaded)
        worker.failed.connect(self.on_update_download_failed)
        self._update_dl = worker
        worker.start()

    def on_update_progress(self, done: int, total: int) -> None:
        if total <= 0 or not self._activity_free():
            return
        self.progress.setVisible(True)
        self.progress.setRange(0, total)
        self.progress.setValue(done)
        self.lbl_status.setText(f"Downloading update  ·  {fmt_bytes(done)} / {fmt_bytes(total)}")

    def on_update_downloaded(self, path: str) -> None:
        self._update_busy = None
        p = Path(path)
        info = self._update_info or {}
        latest = info.get("version") or ""
        self._staged_update = p
        self.append_log(f"Update v{latest} downloaded ({fmt_bytes(p.stat().st_size)}) and verified (SHA-256).")
        self._refresh_update_button()
        if self._activity_free():
            self.set_status(f"Update v{latest} ready — restart to install", ok=True)
        box = QMessageBox(self)
        box.setWindowTitle("Update ready")
        box.setIcon(QMessageBox.Information)
        box.setText(f"Scenery Optimizer v{latest} has been downloaded and verified.")
        box.setInformativeText("Restart now to install it? The app closes, the new version replaces the "
                               "current .exe and starts again.")
        yes = box.addButton("Restart now", QMessageBox.AcceptRole)
        box.addButton("Later", QMessageBox.RejectRole)
        box.exec()
        if box.clickedButton() == yes:
            self.restart_to_update(p)

    def on_update_download_failed(self, msg: str) -> None:
        self._update_busy = None
        self._staged_update = None
        self.append_log(f"Update download failed: {msg}")
        self._refresh_update_button()
        if self._activity_free():
            self.set_status("Update download failed", warn=True)
        QMessageBox.warning(self, "Update failed", f"The update could not be downloaded:\n\n{msg}")

    def restart_to_update(self, staged: Path) -> None:
        if self.current_job is not None:
            QMessageBox.information(self, "Package job running",
                                    "Wait for the package job to finish before restarting to update.")
            return
        try:
            updater.self_update(staged)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(self, "Update failed", f"Could not start the update helper:\n\n{exc}")
            return
        self.append_log("Restarting to apply the update…")
        self.set_status("Restarting to apply the update…", busy=True)
        QApplication.instance().quit()

    def wait_for_threads(self) -> None:
        """Wait for background helper threads so Qt never destroys a running QThread."""
        for t in [self.plan_worker, self.scan_worker, self._update_worker, self._update_dl,
                  *self._threads]:
            try:
                if t is not None and t.isRunning() and t is not self.current_job:
                    t.wait(15000)
            except RuntimeError:
                pass

    def closeEvent(self, event):  # noqa: N802
        if self.current_job is not None and self.current_job.isRunning():
            r = QMessageBox.question(self, "Job running",
                                     "A job is still running. Quitting now may leave a half-built package in work\\out "
                                     "(Community packages are never touched before the job completes).\n\nQuit anyway?",
                                     QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if r != QMessageBox.Yes:
                event.ignore()
                return
        super().closeEvent(event)


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #

def run_cli_update() -> int:
    """Non-interactive update (``--update``): check, download, verify, replace, exit.

    Exits 0 when the app is already current or the update helper was started;
    the helper restarts the new build after this process has exited.
    """
    try:
        info = updater.check_latest()
        if not updater.is_newer(info["version"], APP_VERSION):
            print(f"already up to date (v{APP_VERSION})")
            return 0
        asset = info.get("asset")
        if not asset:
            print("the newest release has no Windows executable attached")
            return 2
        dest = UPDATES_DIR / asset["name"]
        print(f"downloading v{info['version']} ({asset.get('size', 0):,} bytes)…")
        path = updater.download_asset(asset, dest)
        updater.self_update(path)
    except Exception as exc:  # noqa: BLE001
        print(f"update failed: {exc}")
        return 2
    print(f"update to v{info['version']} downloaded and verified — restarting")
    return 0


def main() -> int:
    # a windowed (no console) build has no stdout/stderr; keep print() harmless
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")

    ap = argparse.ArgumentParser(description="Scenery Optimizer dashboard")
    ap.add_argument("--screenshot", help="render the window to a PNG and exit (for testing)")
    ap.add_argument("--select", help="package folder to select in screenshot mode")
    ap.add_argument("--shot-update", action="store_true",
                    help="with --screenshot: run the update check before grabbing")
    ap.add_argument("--community", help="override Community folder for this run")
    ap.add_argument("--version", action="store_true", help="print the version and exit")
    ap.add_argument("--check-update", action="store_true",
                    help="check GitHub for a newer release and exit (1 = update available)")
    ap.add_argument("--update", action="store_true",
                    help="check, download and install the newest release without UI, then restart "
                         "(packaged .exe only)")
    args = ap.parse_args()

    if args.version:
        print(f"Scenery Optimizer {APP_VERSION}")
        return 0
    if args.check_update:
        try:
            info = updater.check_latest()
        except Exception as exc:  # noqa: BLE001
            print(f"update check failed: {exc}")
            return 2
        if updater.is_newer(info["version"], APP_VERSION):
            print(f"update available: v{info['version']} (installed v{APP_VERSION}) — {info['page']}")
            return 1
        print(f"up to date: v{APP_VERSION}")
        return 0
    if args.update:
        return run_cli_update()

    os.environ.setdefault("QT_ENABLE_HIGHDPI_SCALING", "1")
    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    app.setStyleSheet(build_stylesheet())
    font = QFont("Segoe UI", 10)
    app.setFont(font)

    win = MainWindow(community_override=args.community, auto_check_updates=not args.screenshot)
    app.aboutToQuit.connect(win.wait_for_threads)

    def _grab_and_quit() -> None:
        win.grab().save(args.screenshot)
        win.wait_for_threads()
        app.quit()

    if args.screenshot:
        def grab() -> None:
            if args.select:
                win.select(args.select)
            if args.shot_update:
                win.check_updates(manual=False)

                def wait_update() -> None:
                    if win._update_busy or win._update_worker is None:
                        QTimer.singleShot(200, wait_update)
                    else:
                        QTimer.singleShot(400, _grab_and_quit)
                QTimer.singleShot(200, wait_update)
            else:
                QTimer.singleShot(2600, _grab_and_quit)
        win.scan_finished.connect(grab)
        QTimer.singleShot(90000, app.quit)  # safety timeout
    win.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
