"""Copy a distribution with unbuffered I/O for a fresh-path startup experiment.

Does not flush the machine's caches or change the installed application. This is
not a full cold-boot simulation: shared OS DLLs and security caches remain warm.
"""

import argparse
import ctypes
from ctypes import wintypes
import json
from pathlib import Path
import time


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    source = args.source.resolve(strict=True)
    destination = args.destination.resolve()
    if destination.exists():
        parser.error("destination must not already exist")
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    copy_file = kernel32.CopyFileExW
    copy_file.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.c_void_p,
                          ctypes.c_void_p, ctypes.POINTER(wintypes.BOOL), wintypes.DWORD]
    copy_file.restype = wintypes.BOOL
    started = time.perf_counter()
    count = 0
    total_bytes = 0
    for path in source.rglob("*"):
        if path.is_symlink():
            raise RuntimeError(f"Unexpected symbolic link: {path}")
        if not path.is_file():
            continue
        target = destination / path.relative_to(source)
        target.parent.mkdir(parents=True, exist_ok=True)
        if not copy_file(str(path), str(target), None, None, None, 0x1001):
            raise ctypes.WinError(ctypes.get_last_error())
        count += 1
        total_bytes += path.stat().st_size
    print(json.dumps({"destination": str(destination), "files": count,
                      "bytes": total_bytes, "elapsed_s": time.perf_counter() - started}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
