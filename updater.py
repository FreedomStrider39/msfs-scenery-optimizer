#!/usr/bin/env python3
"""
updater.py - GitHub release based auto-update for Scenery Optimizer.

The packaged .exe checks the newest public release of GITHUB_REPO, compares its
tag (v1.2.3) with APP_VERSION and, if it is newer, downloads the release asset
(SceneryOptimizer.exe) after verifying its size and SHA-256 digest.

Installing: a running Windows .exe cannot overwrite itself, so apply_update()
writes a tiny cmd helper into %TEMP% and launches it detached. The helper waits
for this process to exit (retrying while the file is locked), moves the new
build over the old one, starts it and deletes itself.

Only the standard library is used here.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

APP_VERSION = "1.0.5"
GITHUB_REPO = "FreedomStrider39/msfs-scenery-optimizer"
ASSET_NAME = "SceneryOptimizer.exe"
RELEASES_PAGE = f"https://github.com/{GITHUB_REPO}/releases"
LATEST_API = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
USER_AGENT = f"SceneryOptimizer/{APP_VERSION}"


class UpdateError(RuntimeError):
    """A user-presentable update failure (network, API, digest, ...)."""


# --------------------------------------------------------------------------- #
# Versions
# --------------------------------------------------------------------------- #

def parse_version(text: str) -> tuple[int, ...]:
    """'v1.2.3' / '1.2' / 'release 1.2.3-beta' -> (1, 2, 3) (padded to 3 parts)."""
    m = re.search(r"(\d+(?:\.\d+)*)", str(text or ""))
    if not m:
        return (0, 0, 0)
    parts = [int(x) for x in m.group(1).split(".")]
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts)


def is_newer(latest: str, current: str = APP_VERSION) -> bool:
    return parse_version(latest) > parse_version(current)


# --------------------------------------------------------------------------- #
# GitHub release lookup
# --------------------------------------------------------------------------- #

def _pick_asset(assets: list[dict]) -> dict | None:
    for a in assets or []:
        if str(a.get("name", "")).lower() != ASSET_NAME.lower():
            continue
        digest = str(a.get("digest") or "")
        sha = digest.split(":", 1)[1].lower() if digest.lower().startswith("sha256:") else ""
        return {
            "name": a["name"],
            "url": a.get("browser_download_url") or a.get("url"),
            "size": int(a.get("size") or 0),
            "sha256": sha,
        }
    return None


def check_latest(timeout: float = 12.0) -> dict:
    """Return info about the newest GitHub release (raises UpdateError)."""
    req = urllib.request.Request(LATEST_API, headers={
        "User-Agent": USER_AGENT,
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise UpdateError("No published release found on GitHub") from exc
        if exc.code in (403, 429):
            raise UpdateError("GitHub API rate limit reached, try again later") from exc
        raise UpdateError(f"GitHub API error {exc.code}") from exc
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        reason = getattr(exc, "reason", exc)
        raise UpdateError(f"Could not reach GitHub ({reason})") from exc

    tag = str(data.get("tag_name") or data.get("name") or "")
    version = tag.lstrip("vV") or "0.0.0"
    return {
        "version": version,
        "tag": tag,
        "name": str(data.get("name") or tag),
        "notes": str(data.get("body") or ""),
        "page": str(data.get("html_url") or RELEASES_PAGE),
        "published_at": str(data.get("published_at") or ""),
        "prerelease": bool(data.get("prerelease")),
        "asset": _pick_asset(data.get("assets") or []),
    }


# --------------------------------------------------------------------------- #
# Download
# --------------------------------------------------------------------------- #

def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def download_asset(asset: dict, dest: Path, progress=None, timeout: float = 60.0) -> Path:
    """Stream the release asset to *dest*; verify size + SHA-256 when known.

    *progress(done_bytes, total_bytes)* is called while downloading.
    """
    url = asset.get("url")
    if not url:
        raise UpdateError("The release has no downloadable executable")
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    total = int(asset.get("size") or 0)
    want = (asset.get("sha256") or "").lower()
    h = hashlib.sha256()
    got = 0
    req = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT,
        "Accept": "application/octet-stream",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp, open(part, "wb") as fh:
            while True:
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                fh.write(chunk)
                h.update(chunk)
                got += len(chunk)
                if progress is not None:
                    progress(got, total)
    except urllib.error.HTTPError as exc:
        part.unlink(missing_ok=True)
        raise UpdateError(f"Download failed (HTTP {exc.code})") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        part.unlink(missing_ok=True)
        raise UpdateError(f"Download failed ({getattr(exc, 'reason', exc)})") from exc
    except BaseException:
        part.unlink(missing_ok=True)
        raise
    if total and got != total:
        part.unlink(missing_ok=True)
        raise UpdateError(f"Download incomplete ({got:,} of {total:,} bytes)")
    if want and h.hexdigest() != want:
        part.unlink(missing_ok=True)
        raise UpdateError("Downloaded file failed the SHA-256 integrity check")
    os.replace(part, dest)
    return dest


# --------------------------------------------------------------------------- #
# Install: replace the running exe from a detached helper
# --------------------------------------------------------------------------- #

def apply_update(new_exe: Path, current_exe: Path) -> Path:
    """Schedule *new_exe* to replace *current_exe* once this process exits.

    The helper also starts the new build again. Call this last and quit the app
    immediately afterwards. Returns the path of the helper script.
    """
    new_exe = Path(new_exe).resolve()
    current_exe = Path(current_exe).resolve()
    if os.name != "nt":
        raise UpdateError("Self-replacement is only supported on Windows")
    if not new_exe.exists():
        raise UpdateError("The downloaded update file is missing")
    helper = Path(tempfile.gettempdir()) / f"scenery-optimizer-update-{os.getpid()}.cmd"
    script = (
        "@echo off\r\n"
        "setlocal\r\n"
        f'set "NEW={new_exe}"\r\n'
        f'set "DST={current_exe}"\r\n'
        "set /a tries=0\r\n"
        ":retry\r\n"
        "set /a tries+=1\r\n"
        "if %tries% gtr 120 goto giveup\r\n"
        'move /Y "%NEW%" "%DST%" >nul 2>&1\r\n'
        "if not errorlevel 1 goto done\r\n"
        "ping -n 2 127.0.0.1 >nul\r\n"
        "goto retry\r\n"
        ":done\r\n"
        f'start "" /D "{current_exe.parent}" "%DST%"\r\n'
        '(goto) 2>nul & del "%~f0"\r\n'
        ":giveup\r\n"
        "exit /b 1\r\n"
    )
    helper.write_bytes(script.encode("mbcs", errors="replace"))
    flags = 0
    if os.name == "nt":
        flags = (getattr(subprocess, "DETACHED_PROCESS", 0x8)
                 | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200))
    subprocess.Popen(
        ["cmd.exe", "/d", "/c", str(helper)],
        cwd=str(Path(tempfile.gettempdir())),
        creationflags=flags,
        close_fds=True,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    return helper


def self_update(new_exe: Path) -> Path:
    """Replace the running executable (frozen build only)."""
    if not getattr(sys, "frozen", False):
        raise UpdateError("Self-update is only available in the packaged .exe build")
    return apply_update(new_exe, Path(sys.executable))
