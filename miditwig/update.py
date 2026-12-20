# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Akame Lucy
"""Check GitHub releases and update script installations."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tarfile
import tempfile
from typing import NamedTuple
import urllib.request

from . import __version__

REPO = "Akame-Lucy/Miditwig"
LATEST_URL = f"https://api.github.com/repos/{REPO}/releases/latest"
SCRIPT_DIR = os.path.expanduser("~/.local/share/miditwig")


class Release(NamedTuple):
    version: str
    url: str
    assets: dict


def parse(v) -> tuple | None:
    if not isinstance(v, str):
        return None
    match = re.fullmatch(r"v?([0-9]+)\.([0-9]+)\.([0-9]+)", v)
    return tuple(map(int, match.groups())) if match else None


def newer(version, current=__version__) -> bool:
    a, b = parse(version), parse(current)
    return a is not None and b is not None and a > b


def latest(timeout=5) -> Release | None:
    try:
        request = urllib.request.Request(LATEST_URL, headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": f"Miditwig/{__version__}",
        })
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data = json.loads(response.read(1024 * 1024))
        tag = data.get("tag_name")
        if data.get("draft") or data.get("prerelease") or not parse(tag):
            return None
        url = data["html_url"]
        if not url.startswith(f"https://github.com/{REPO}/releases/"):
            return None
        assets = {a["name"]: a["browser_download_url"] for a in data.get("assets", [])}
        return Release(tag.removeprefix("v"), url, assets)
    except Exception:
        return None


def install_kind() -> str:
    if os.environ.get("FLATPAK_ID"):
        return "flatpak"
    path = Path(__file__).resolve()
    if path.is_relative_to(Path(SCRIPT_DIR).resolve()):
        return "script"
    return "package" if path.is_relative_to("/usr") else "pip"


def auto_check_default(kind) -> bool:
    return kind in ("script", "pip")


def how_to_update(kind) -> str:
    return {
        "script": "Run `miditwig update` in a terminal.",
        "flatpak": "Update it from your software centre, or run `flatpak update io.github.akame_lucy.Miditwig`.",
        "package": "Update it with your system's package manager.",
        "pip": "Download the new wheel from the release page and install it with pip.",
    }[kind]


def _download(url, path):
    if not url.startswith(f"https://github.com/{REPO}/releases/download/"):
        raise ValueError("Unexpected release asset URL.")
    remaining = 50 * 1024 * 1024
    digest = hashlib.sha256()
    with urllib.request.urlopen(url, timeout=30) as response, path.open("wb") as out:
        if not response.geturl().startswith("https://"):  # urllib would follow a redirect down to http
            raise ValueError("Insecure redirect.")
        while chunk := response.read(min(65536, remaining + 1)):
            remaining -= len(chunk)
            if remaining < 0:
                raise ValueError("Release asset exceeds 50 MiB.")
            digest.update(chunk)
            out.write(chunk)
    return digest.hexdigest()


def _extract(archive, dest):
    dest.mkdir()
    options = {"filter": tarfile.data_filter} if hasattr(tarfile, "data_filter") else {}
    with tarfile.open(archive, "r:gz") as tar:
        for member in tar:
            # The data filter allows some links and strips leading slashes.
            path = Path(member.name)
            if (path.is_absolute() or ".." in path.parts
                    or not (member.isfile() or member.isdir())):
                raise ValueError("Unsafe release archive.")
            tar.extract(member, dest, **options)
    roots = list(dest.iterdir())
    if len(roots) != 1 or not (roots[0] / "install.sh").is_file():
        raise ValueError("Expected one folder containing install.sh.")
    return str(roots[0] / "install.sh")


def install(release, mode="desktop", log=print) -> int:
    try:
        if install_kind() != "script":
            raise ValueError("Only script installations can update this way.")
        if mode not in ("desktop", "headless") or not parse(release.version):
            raise ValueError("Invalid install mode or release version.")
        name = f"miditwig-{release.version}-src.tar.gz"
        if name not in release.assets or "SHA256SUMS" not in release.assets:
            raise ValueError("Release is missing the source archive or SHA256SUMS.")
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / name
            sums = Path(tmp) / "SHA256SUMS"
            digest = _download(release.assets[name], archive)
            _download(release.assets["SHA256SUMS"], sums)
            with sums.open(encoding="utf-8") as lines:
                if not any(line.rstrip("\n") == f"{digest}  {name}" for line in lines):
                    raise ValueError("Source archive checksum mismatch.")
            script = _extract(archive, Path(tmp) / "source")
            status = subprocess.call(["bash", script] + (["--headless"] if mode == "headless" else []),
                                     env=dict(os.environ, MIDITWIG_UPDATE="1"))  # install.sh: keep the user's choices
            if status:
                log(f"Installer exited with status {status}.")
            return status
    except Exception as exc:
        log("Update failed: " + " ".join(str(exc).splitlines()))
        return 1
