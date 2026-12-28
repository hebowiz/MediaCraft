"""Stage chapter tools and, for source development, the Composer muxer."""

import argparse
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
CACHE = ROOT / "vendor" / "mkvtoolnix-downloads"
VERSION = "99.0"
BINARY = f"mkvtoolnix-64-bit-{VERSION}.7z"
SOURCE = f"mkvtoolnix-{VERSION}.tar.xz"
BASE = "https://mkvtoolnix.download"
ARCHIVES = {
    BINARY: (f"{BASE}/windows/releases/{VERSION}/{BINARY}",
             "b63eeabb46cecc6aee895f86156b373becd0effd54b804b46adcd286dd372a21"),
    SOURCE: (f"{BASE}/sources/{SOURCE}",
             "bcd99b49b0d18f0d7321fbbe36bbc7d2456dbfe707ba6ac3ce3f9e6bfcacaed6"),
}
TOOLS = ("mkvextract.exe", "mkvpropedit.exe")
FILES = (*TOOLS, "data/portable-app", "doc/COPYING.txt", "doc/README.txt",
         "doc/licenses", "locale/ja/LC_MESSAGES/mkvtoolnix.mo")


def verify(path: Path, expected: str) -> None:
    with path.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
            raise ValueError(f"SHA-256 mismatch: {path}")


def fetch(name: str) -> Path:
    url, digest = ARCHIVES[name]
    CACHE.mkdir(parents=True, exist_ok=True)
    path = CACHE / name
    if path.is_file():
        verify(path, digest)
        return path
    print(f"Downloading {url}", flush=True)
    with tempfile.TemporaryDirectory(dir=CACHE) as temp:
        download = Path(temp) / name
        request = urllib.request.Request(url, headers={"User-Agent": "MediaCraft-setup"})
        with urllib.request.urlopen(request, timeout=120) as response, download.open("xb") as out:
            shutil.copyfileobj(response, out)
        verify(download, digest)
        download.replace(path)
    return path


def stage(destination: Path, *, composer=False) -> None:
    binary = fetch(BINARY)
    source = fetch(SOURCE)
    destination.mkdir(parents=True, exist_ok=True)
    tar = Path(os.environ["SystemRoot"]) / "System32" / "tar.exe"
    with tempfile.TemporaryDirectory(dir=CACHE) as temp:
        extra = ("mkvmerge.exe",) if composer else ()
        subprocess.run([tar, "-xf", binary, "-C", temp,
                        *(f"mkvtoolnix/{name}" for name in FILES + extra)], check=True)
        folder = Path(temp) / "mkvtoolnix"
        # The portable 7z omits fmt's license. Take it from the matching source.
        fmt = f"mkvtoolnix-{VERSION}/doc/licenses/fmt-BSD.rst"
        subprocess.run([tar, "-xf", source, "-C", temp, fmt], check=True)
        shutil.copyfile(Path(temp) / fmt, folder / "doc/licenses/fmt-BSD.txt")
        for name in (*FILES, "doc/licenses/LGPL-2.1.txt"):
            if not (folder / name).exists():
                raise FileNotFoundError(name)
        (folder / "BUILD.txt").write_text(
            "".join(f"{url}\nSHA256 {digest}\n" for url, digest in ARCHIVES.values()),
            encoding="utf-8",
        )
        for exe in TOOLS + extra:
            result = subprocess.run([folder / exe, "--version"], check=True,
                                    capture_output=True, timeout=15)
            if not result.stdout.startswith(f"{Path(exe).stem} v{VERSION} ".encode()):
                raise ValueError(f"Unexpected version: {exe}")
        shutil.copytree(folder, destination / "mkvtoolnix", dirs_exist_ok=True)
    if destination != ROOT / "vendor":
        # Keep source available alongside the application ZIP, without inflating it.
        shutil.copyfile(source, destination.parent / SOURCE)
        verify(destination.parent / SOURCE, ARCHIVES[SOURCE][1])
    print(f"Staged MKVToolNix {VERSION} in {destination}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--package", action="store_true", help="Stage in the Windows distribution")
    args = parser.parse_args()
    stage(ROOT / "dist" / "MediaCraft" if args.package else ROOT / "vendor", composer=not args.package)
