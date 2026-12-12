"""Measure a Windows GUI launch without changing the application being measured.

Requires psutil in the diagnostic Python environment. Results describe window
visibility/message responsiveness, not guaranteed playback readiness or first paint.
Only the process launched by this script is closed, using WM_CLOSE.
"""

import argparse
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import subprocess
import time

import psutil


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--runs", type=int, default=5)
    parser.add_argument("--timeout", type=float, default=60)
    parser.add_argument("--settle", type=float, default=2)
    parser.add_argument("--shell", action="store_true")
    parser.add_argument("--expected-exe", type=Path)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    command = args.command
    if command and command[0] == "--":
        command = command[1:]
    if not command:
        parser.error("a command is required")

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumWindows.argtypes = [callback_type, wintypes.LPARAM]
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.SendMessageTimeoutW.argtypes = [
        wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
        wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_size_t),
    ]
    user32.SendMessageTimeoutW.restype = ctypes.c_ssize_t
    user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    kernel32.K32EnumProcessModules.argtypes = [
        wintypes.HANDLE, ctypes.POINTER(wintypes.HMODULE), wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.K32GetModuleBaseNameW.argtypes = [
        wintypes.HANDLE, wintypes.HMODULE, wintypes.LPWSTR, wintypes.DWORD,
    ]

    records = []
    args.output.parent.mkdir(parents=True, exist_ok=True)
    for run in range(args.runs):
        old_pids = set(psutil.pids()) if args.shell else set()
        start = time.perf_counter()
        if args.shell:
            if not args.expected_exe or len(command) != 1:
                parser.error("--shell requires --expected-exe and one shortcut/media path")
            os.startfile(command[0])
            process = None
            while time.perf_counter() - start < args.timeout and process is None:
                for candidate in psutil.process_iter(["pid", "exe"]):
                    if candidate.pid not in old_pids and candidate.info["exe"] and Path(candidate.info["exe"]) == args.expected_exe:
                        process = candidate
                        break
                time.sleep(0.01)
            if process is None:
                raise RuntimeError("Shell did not start a new matching process")
            child = None
        else:
            child = subprocess.Popen(command)
            process = psutil.Process(child.pid)
        root_process = process
        record = {"run": run + 1, "pid": process.pid, "clock_started_s": start,
                  "process_created_s": time.perf_counter() - start, "modules": {}}
        process_handle = None
        handle_pid = None
        visible_at = None
        responsive_at = None
        main_visible_at = None
        main_responsive_at = None
        main_handle = None
        samples = []
        last_sample = -1.0
        while root_process.is_running():
            elapsed = time.perf_counter() - start
            if elapsed > args.timeout:
                record["timeout"] = True
                break
            windows = []
            try:
                family = {p.pid: p for p in [root_process, *root_process.children(recursive=True)]}
            except psutil.NoSuchProcess:
                break

            @callback_type
            def visit(handle, _param):
                pid = wintypes.DWORD()
                user32.GetWindowThreadProcessId(handle, ctypes.byref(pid))
                if pid.value in family and user32.IsWindowVisible(handle):
                    title = ctypes.create_unicode_buffer(512)
                    user32.GetWindowTextW(handle, title, len(title))
                    if "MediaCraft" in title.value:
                        windows.append((handle, title.value, pid.value))
                return True

            user32.EnumWindows(visit, 0)
            if windows:
                windows.sort(key=lambda item: item[1].startswith("MediaCraft — 起動中"))
                main_handle, title, window_pid = windows[0]
                process = family[window_pid]
                record["window_pid"] = window_pid
                if visible_at is None:
                    visible_at = time.perf_counter() - start
                    record["window_title"] = title
                if not title.startswith("MediaCraft — 起動中") and main_visible_at is None:
                    main_visible_at = time.perf_counter() - start
                result = ctypes.c_size_t()
                if user32.SendMessageTimeoutW(main_handle, 0, 0, 0, 2, 20, ctypes.byref(result)):
                    if responsive_at is None:
                        responsive_at = time.perf_counter() - start
                    if not title.startswith("MediaCraft — 起動中") and main_responsive_at is None:
                        main_responsive_at = time.perf_counter() - start
            if elapsed - last_sample >= 0.1:
                last_sample = elapsed
                if not windows:
                    process = list(family.values())[-1]
                if handle_pid != process.pid:
                    if process_handle:
                        kernel32.CloseHandle(process_handle)
                    process_handle = kernel32.OpenProcess(0x410, False, process.pid)
                    handle_pid = process.pid
                modules = (wintypes.HMODULE * 2048)()
                needed = wintypes.DWORD()
                if process_handle and kernel32.K32EnumProcessModules(process_handle, modules, ctypes.sizeof(modules), ctypes.byref(needed)):
                    for module in modules[:min(len(modules), needed.value // ctypes.sizeof(wintypes.HMODULE))]:
                        name = ctypes.create_unicode_buffer(260)
                        kernel32.K32GetModuleBaseNameW(process_handle, module, name, len(name))
                        lower = name.value.lower()
                        if any(term in lower for term in ("python311", "qt6core", "qt6gui", "qt6widgets", "avcodec", "avformat", "libmpv")):
                            record["modules"].setdefault(name.value, round(time.perf_counter() - start, 4))
                try:
                    cpu = process.cpu_times()
                    io = process.io_counters()
                    samples.append({"s": round(elapsed, 4), "cpu_s": cpu.user + cpu.system,
                                    "read_bytes": io.read_bytes, "rss": process.memory_info().rss})
                except psutil.NoSuchProcess:
                    break
            if main_responsive_at is not None and elapsed >= main_responsive_at + args.settle:
                break
            time.sleep(0.01)

        record.update(window_visible_s=visible_at, window_responsive_s=responsive_at,
                      main_window_visible_s=main_visible_at,
                      main_window_responsive_s=main_responsive_at, samples=samples)
        if process_handle:
            kernel32.CloseHandle(process_handle)
        if root_process.is_running() and main_handle:
            user32.PostMessageW(main_handle, 0x0010, 0, 0)
            try:
                root_process.wait(timeout=15)
            except psutil.TimeoutExpired:
                record["close_timeout"] = True
        record["exit_code"] = child.poll() if child else (None if root_process.is_running() else 0)
        records.append(record)
        args.output.write_text(json.dumps({"command": command, "records": records}, indent=2), encoding="utf-8")
        print(json.dumps({key: value for key, value in record.items() if key != "samples"}), flush=True)
        if root_process.is_running():
            raise RuntimeError(f"Process {root_process.pid} is still running; no forced termination attempted")
        time.sleep(0.5)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
