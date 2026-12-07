"""Hardware detection, live telemetry sampling, and configuration guidance.

Reports only what it can measure. Fields it cannot measure are None with a reason; nothing is estimated silently.
The KV-cache estimate is arithmetic from the model's reported architecture, labelled as an estimate.
"""
from __future__ import annotations

import os
import platform
import re
import shutil
import subprocess
import sys


def _run(cmd: list[str], timeout: float = 5) -> str | None:
    exe = shutil.which(cmd[0])
    if not exe:
        return None
    try:
        r = subprocess.run([exe, *cmd[1:]], capture_output=True, text=True, timeout=timeout)
        return r.stdout if r.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def ram_bytes() -> tuple[int | None, int | None]:
    try:
        import psutil
        vm = psutil.virtual_memory()
        return vm.total, vm.available
    except ImportError:
        pass
    if sys.platform.startswith("linux"):
        try:
            info = dict(l.split(":", 1) for l in open("/proc/meminfo"))
            return int(info["MemTotal"].split()[0]) * 1024, int(info["MemAvailable"].split()[0]) * 1024
        except (OSError, KeyError, ValueError):
            return None, None
    if os.name == "nt":
        try:
            import ctypes

            class MS(ctypes.Structure):
                _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                            ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                            ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                            ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                            ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
            m = MS()
            m.dwLength = ctypes.sizeof(MS)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m))
            return m.ullTotalPhys, m.ullAvailPhys
        except Exception:
            return None, None
    if sys.platform == "darwin":
        out = _run(["sysctl", "-n", "hw.memsize"])
        return (int(out.strip()), None) if out else (None, None)
    return None, None


def gpus() -> list[dict]:
    out = []
    q = _run(["nvidia-smi", "--query-gpu=name,memory.total,memory.used,utilization.gpu,temperature.gpu,power.draw,"
              "driver_version,compute_cap", "--format=csv,noheader,nounits"])
    if q:
        for line in q.strip().splitlines():
            f = [x.strip() for x in line.split(",")]
            if len(f) < 7:
                continue
            num = lambda x: float(x) if re.fullmatch(r"\d+(?:\.\d+)?", x or "") else None
            out.append({"vendor": "nvidia", "name": f[0], "vram_total_mb": num(f[1]), "vram_used_mb": num(f[2]),
                        "util_pct": num(f[3]), "temp_c": num(f[4]), "power_w": num(f[5]), "driver": f[6],
                        "compute_capability": f[7] if len(f) > 7 else None})
    r = _run(["rocm-smi", "--showproductname", "--showmeminfo", "vram", "--csv"])
    if r:
        out.append({"vendor": "amd", "raw": r.strip()[:2000]})
    if sys.platform == "darwin" and platform.machine() == "arm64":
        chip = _run(["sysctl", "-n", "machdep.cpu.brand_string"])
        out.append({"vendor": "apple", "name": (chip or "Apple Silicon").strip(), "unified_memory": True})
    if not out and _run(["xpu-smi", "discovery"]):
        out.append({"vendor": "intel", "name": "Intel GPU (xpu-smi)"})
    return out


def pcie_telemetry(*, activity=True) -> dict:
    """Actual NVIDIA link parameters and optional sampled RX/TX rates in MB/s.

    Unsupported driver fields (including some WDDM drivers) stay unavailable.
    dmon throughput is device-wide, not attributable to a specific process.
    """
    query = ["nvidia-smi", "--query-gpu=index,pcie.link.gen.current,pcie.link.gen.max,pcie.link.width.current,pcie.link.width.max",
             "--format=csv,noheader,nounits"]
    rows = {}
    raw = _run(query, timeout=3)
    def number(v):
        return int(v) if re.fullmatch(r"\d+", v) else None
    for line in (raw or "").splitlines():
        parts = [x.strip() for x in line.split(",")]
        if len(parts) == 5 and parts[0].isdigit():
            rows[int(parts[0])] = dict(zip(("generation_current", "generation_max", "width_current", "width_max"), map(number, parts[1:])))
    if activity:
        output = _run(["nvidia-smi", "dmon", "-s", "t", "-c", "1"], timeout=3)
        header = None
        for line in (output or "").splitlines():
            fields = line.lstrip("# ").split()
            if line.lstrip().startswith("#"):
                if {"gpu", "rxpci", "txpci"} <= set(fields):
                    header = fields
                continue
            if header and len(fields) == len(header):
                record = dict(zip(header, fields))
                if record["gpu"].isdigit():
                    row = rows.setdefault(int(record["gpu"]), {})
                    row.update(rx_mb_s=number(record["rxpci"]), tx_mb_s=number(record["txpci"]))
    for row in rows.values():
        row.setdefault("rx_mb_s", None)
        row.setdefault("tx_mb_s", None)
    return {"devices": [{"index": i, **row} for i, row in sorted(rows.items())],
            "source": "nvidia-smi link query; dmon PCIe throughput (MB/s)" if activity else "nvidia-smi link query",
            "scope": "device-wide; not process-attributed",
            "activity_available": any(r.get("rx_mb_s") is not None or r.get("tx_mb_s") is not None for r in rows.values())}


def numa_topology() -> dict:
    """OS-reported NUMA topology; no implied memory binding."""
    from pathlib import Path
    nodes = []
    if sys.platform.startswith("linux"):
        for p in sorted(Path("/sys/devices/system/node").glob("node[0-9]*")):
            try:
                nodes.append({"node": int(p.name[4:]), "cpus": (p / "cpulist").read_text().strip()})
            except (OSError, ValueError):
                continue
        return {"nodes": nodes, "source": "linux sysfs", "available": bool(nodes)}
    if os.name == "nt":
        try:
            import ctypes
            high = ctypes.c_ulong()
            if ctypes.windll.kernel32.GetNumaHighestNodeNumber(ctypes.byref(high)):
                return {"highest_node_number": high.value, "source": "GetNumaHighestNodeNumber", "available": True}
        except (AttributeError, OSError):
            pass
    return {"available": False, "source": "no supported NUMA topology API on this host"}


def cpu() -> dict:
    flags = []
    if sys.platform.startswith("linux"):
        try:
            txt = open("/proc/cpuinfo").read()
            m = re.search(r"^flags\s*:\s*(.*)$", txt, re.M)
            if m:
                fl = set(m.group(1).split())
                flags = [f for f in ("avx2", "avx512f", "avx512_bf16", "amx_tile", "fma") if f in fl]
            model = re.search(r"^model name\s*:\s*(.*)$", txt, re.M)
            name = model.group(1) if model else platform.processor()
        except OSError:
            name = platform.processor()
    else:
        name = platform.processor() or platform.machine()
    return {"name": name, "logical_cores": os.cpu_count(), "arch": platform.machine(), "flags": flags}


def detect() -> dict:
    total, avail = ram_bytes()
    g = gpus()
    d = {"os": f"{platform.system()} {platform.release()}", "python": sys.version.split()[0], "cpu": cpu(),
         "ram_total_gb": round(total / 2**30, 1) if total else None,
         "ram_available_gb": round(avail / 2**30, 1) if avail else None, "gpus": g,
         "wsl": "microsoft" in platform.release().lower()}
    d["numa"] = numa_topology()
    if any(x.get("vendor") == "nvidia" for x in g):
        d["pcie"] = pcie_telemetry(activity=False)
    d["profile"] = suggest_profile(d)
    return d


def suggest_profile(d: dict) -> dict:
    g = d["gpus"]
    if any(x["vendor"] == "nvidia" for x in g):
        kind = "nvidia"
    elif any(x["vendor"] == "amd" for x in g):
        kind = "amd"
    elif any(x["vendor"] == "apple" for x in g):
        kind = "apple"
    elif any(x["vendor"] == "intel" for x in g):
        kind = "intel"
    else:
        kind = "cpu"
    notes = {
        "nvidia": "Use a CUDA build of the backend; keep the KV cache on GPU if it fits, otherwise expect RAM offload.",
        "amd": "Use a ROCm/HIP or Vulkan build of the backend.",
        "apple": "Use Metal (llama.cpp/Ollama) or MLX; unified memory is shared between weights and KV cache.",
        "intel": "Use a SYCL/oneAPI or Vulkan build of the backend.",
        "cpu": "CPU-only: prefer small contexts and Q4 quantization; prefill at long context will be slow.",
    }
    return {"accelerator": kind, "advice": notes[kind],
            "harness_note": "the harness cannot change kernels, quantization or offload; it exposes and measures them"}


def kv_cache_estimate(model_info: dict, num_ctx: int, bytes_per_elem: float = 2.0) -> dict:
    """Estimate KV-cache memory from GGUF-style model_info keys. Assumes full attention in every layer; hybrid/linear-
    attention architectures use less, sliding-window models less still. This is an estimate, not a measurement."""
    def find(suffix):
        for k, v in model_info.items():
            if k.endswith(suffix) and isinstance(v, (int, float)):
                return int(v)
        return None
    layers = find(".block_count")
    kv_heads = find(".attention.head_count_kv") or find(".attention.head_count")
    k_len = find(".attention.key_length")
    v_len = find(".attention.value_length")
    if not k_len:
        emb, heads = find(".embedding_length"), find(".attention.head_count")
        if emb and heads:
            k_len = v_len = emb // heads
    if not (layers and kv_heads and k_len):
        return {"available": False, "reason": "model_info lacks block_count/head_count_kv/key_length"}
    per_token = layers * kv_heads * (k_len + (v_len or k_len)) * bytes_per_elem
    total = per_token * num_ctx
    return {"available": True, "layers": layers, "kv_heads": kv_heads, "head_dim": k_len,
            "bytes_per_token": int(per_token), "total_gb_at_num_ctx": round(total / 2**30, 2), "num_ctx": num_ctx,
            "assumes": f"full attention in all layers, {bytes_per_elem:g}-byte cache elements (f16); q8_0 KV ≈ half"}


def sample() -> dict:
    """One telemetry sample. Missing sensors are reported as unavailable, never guessed."""
    s = {"ts": __import__("time").time()}
    try:
        import psutil
        s["cpu_pct"] = psutil.cpu_percent(interval=None)
        vm = psutil.virtual_memory()
        s["ram_used_gb"] = round((vm.total - vm.available) / 2**30, 2)
        s["ram_total_gb"] = round(vm.total / 2**30, 2)
    except ImportError:
        s["cpu_pct"] = None
        s["cpu_note"] = "install psutil for CPU/RAM telemetry"
    g = gpus()
    s["gpus"] = [{k: x.get(k) for k in ("name", "util_pct", "vram_used_mb", "vram_total_mb", "temp_c", "power_w")}
                 for x in g if x.get("vendor") == "nvidia"]
    if s["gpus"]:
        s["pcie"] = pcie_telemetry()
    if not s["gpus"]:
        s["gpu_note"] = "no GPU telemetry source available (nvidia-smi not found)"
    return s


class ResourceMonitor:
    """Opt-in bounded-rate system samples. Sampled peaks are lower bounds, not exact
    process attribution. No missing sensor is replaced by an estimate."""
    def __init__(self, interval=1.0, max_samples=3600):
        import threading
        self.interval=max(.25,float(interval));self.maximum=max(1,int(max_samples));self.samples=[];self.stop=threading.Event();self.thread=None;self.error=None
    def _record(self):
        try:
            if len(self.samples)<self.maximum:self.samples.append(sample())
        except Exception as e:self.error=type(e).__name__+': '+str(e)
    def __enter__(self):
        import threading
        def loop():
            while not self.stop.is_set() and len(self.samples)<self.maximum:
                self._record();self.stop.wait(self.interval)
        self.thread=threading.Thread(target=loop,daemon=True);self.thread.start();return self
    def __exit__(self,*args):
        self.stop.set();self.thread.join(timeout=12)
        if self.thread.is_alive():self.error='sensor sampler did not finish before deadline'
    def summary(self):
        samples=list(self.samples)
        def values(k):return [s[k] for s in samples if isinstance(s.get(k),(int,float))]
        def peak(k):v=values(k);return max(v) if v else None
        by={}
        for s in samples:
            for i,g in enumerate(s.get('gpus',[])):
                d=by.setdefault(i,{'name':g.get('name'),'sampled_peak_vram_mb':None,'sampled_peak_util_pct':None})
                for src,dst in [('vram_used_mb','sampled_peak_vram_mb'),('util_pct','sampled_peak_util_pct')]:
                    v=g.get(src)
                    if isinstance(v,(int,float)):d[dst]=v if d[dst] is None else max(v,d[dst])
        pcie = {}
        for s in samples:
            for link in (s.get("pcie") or {}).get("devices", []):
                dst = pcie.setdefault(link["index"], {"index": link["index"], "sampled_peak_rx_mb_s": None, "sampled_peak_tx_mb_s": None})
                for key in ("rx", "tx"):
                    v = link.get(key + "_mb_s")
                    field = "sampled_peak_" + key + "_mb_s"
                    if isinstance(v, (int, float)):
                        dst[field] = v if dst[field] is None else max(v, dst[field])
        return {'pcie': list(pcie.values()), 'samples':len(samples),'sampled_peak_ram_gb':peak('ram_used_gb'),'sampled_peak_cpu_pct':peak('cpu_pct'),'gpus':list(by.values()),'interval_s':self.interval,'sensor_error':self.error,'scope':'whole system; sampled peaks, not per-process exact maxima'}
