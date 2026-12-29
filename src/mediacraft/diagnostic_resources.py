"""Windows counters sampled outside the Qt thread. Missing data stays missing."""
import ctypes as ct
from ctypes import wintypes as wt
import os
from time import perf_counter as monotonic


class Value(ct.Structure):
    _fields_ = [("status", wt.DWORD), ("number", ct.c_double)]


class Item(ct.Structure):
    _fields_ = [("name", wt.LPWSTR), ("value", Value)]


class Counters:
    def __init__(self):
        self.previous = {}
        self.handles = {}
        self.query = ct.c_void_p()
        self.api = ct.WinDLL("pdh")
        self.kernel = ct.WinDLL("kernel32")
        self.kernel.OpenProcess.restype = ct.c_void_p
        if self.api.PdhOpenQueryW(None, 0, ct.byref(self.query)):
            return
        for name, path in {
            "cpu": r"\Processor(*)\% Processor Time",
            "disk_read": r"\LogicalDisk(*)\Disk Read Bytes/sec",
            "disk_idle": r"\LogicalDisk(*)\% Idle Time",
            "disk_response": r"\LogicalDisk(*)\Avg. Disk sec/Read",
            "disk_queue": r"\LogicalDisk(*)\Avg. Disk Queue Length",
            "gpu": r"\GPU Engine(*)\Utilization Percentage",
            "gpu_memory": r"\GPU Process Memory(*)\Dedicated Usage",
        }.items():
            handle = ct.c_void_p()
            if not self.api.PdhAddEnglishCounterW(self.query, path, 0, ct.byref(handle)):
                self.handles[name] = handle

    def values(self, key):
        if key not in self.handles:
            return {}
        size, count = wt.DWORD(), wt.DWORD()
        args = self.handles[key], 0x8200, ct.byref(size), ct.byref(count)
        read = self.api.PdhGetFormattedCounterArrayW
        read(*args, None)
        if not 0 < size.value < 16*1024*1024:
            return {}
        block = ct.create_string_buffer(size.value)
        if read(*args, block):
            return {}
        rows = ct.cast(block, ct.POINTER(Item))
        return {rows[i].name: rows[i].value.number for i in range(count.value)
                if rows[i].value.status in (0, 1)}

    def process(self, pid):
        k = self.kernel
        handle = ct.c_void_p(k.OpenProcess(0x410, False, int(pid)))
        if not handle:
            return {}
        try:
            times = (ct.c_uint64 * 4)()
            io = (ct.c_uint64 * 6)()
            mem = (ct.c_size_t * 11)()
            row = {}
            if k.K32GetProcessMemoryInfo(handle, mem, ct.sizeof(mem)):
                row["rss"] = mem[2] if ct.sizeof(ct.c_size_t) == 8 else mem[3]
            if k.GetProcessTimes(handle, *(ct.byref(times, i*8) for i in range(4))) and k.GetProcessIoCounters(handle, io):
                t, cpu = monotonic(), (times[2]+times[3])*1e-7
                row.update(read_bytes=io[3], write_bytes=io[4], cpu_seconds=cpu)
                if prev := self.previous.get(pid):
                    dt = max(.001, t-prev[0])
                    row.update(process_cpu=100*(cpu-prev[1])/dt/(os.cpu_count() or 1),
                               process_read=(io[3]-prev[2])/dt, process_write=(io[4]-prev[3])/dt)
                self.previous[pid] = (t,cpu,io[3],io[4])
            return row
        finally:
            k.CloseHandle(handle)

    def sample(self, drive, workers):
        pid = os.getpid()
        data = self.process(pid)
        data["workers"] = {str(w): self.process(w) for w in workers if w}
        mem = (ct.c_uint64 * 8)()
        mem[0] = ct.sizeof(mem)
        if self.kernel.GlobalMemoryStatusEx(mem):
            data["available_bytes"] = mem[2]
        if self.query and not self.api.PdhCollectQueryData(self.query):
            cores = self.values("cpu")
            data.update(cpu=cores.pop("_Total", None), cores=cores)
            for name in ("disk_read", "disk_idle", "disk_response", "disk_queue"):
                if (v := self.values(name).get(drive)) is not None:
                    if name == "disk_idle":
                        data["disk_busy"] = max(0.,min(100.,100-v))
                    else:
                        data[name] = v
            prefix = f"pid_{pid}_"
            engines = {n:v for n,v in self.values("gpu").items() if n.startswith(prefix)}
            for kind in ("VideoDecode","3D","Copy"):
                values = [v for n,v in engines.items() if n.endswith("engtype_"+kind)]
                if values:
                    data["gpu_"+kind] = max(values)
            memory = [v for n,v in self.values("gpu_memory").items() if n.startswith(prefix)]
            if memory:
                data["gpu_memory"] = sum(memory)
        return data

    def close(self):
        if self.query:
            self.api.PdhCloseQuery(self.query)
