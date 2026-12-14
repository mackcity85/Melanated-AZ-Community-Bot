"""Cross-platform hardware discovery with safe Windows fallbacks."""
from __future__ import annotations

import os
import platform
import shutil
import subprocess
from dataclasses import asdict, dataclass

import psutil


@dataclass
class HardwareProfile:
    os_name: str
    os_version: str
    architecture: str
    cpu: str
    logical_cores: int
    ram_gb: float
    free_disk_gb: float
    gpu: str
    profile: str
    model_guidance: str

    def to_dict(self) -> dict:
        return asdict(self)


def _windows_gpu_name() -> str:
    if platform.system() != "Windows":
        return "Not detected"
    command = [
        "powershell", "-NoProfile", "-NonInteractive", "-Command",
        "Get-CimInstance Win32_VideoController | Select-Object -ExpandProperty Name",
    ]
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=8, check=False)
        names = [line.strip() for line in result.stdout.splitlines() if line.strip()]
        return "; ".join(names) if names else "Not detected"
    except (OSError, subprocess.TimeoutExpired):
        return "Not detected"


def detect_hardware() -> HardwareProfile:
    ram_gb = psutil.virtual_memory().total / (1024 ** 3)
    free_disk_gb = shutil.disk_usage(os.path.expanduser("~")).free / (1024 ** 3)
    if ram_gb < 12:
        profile = "Lite"
        guidance = "Prefer small quantized models (roughly 1B–3B). CPU-only mode is supported."
    elif ram_gb < 24:
        profile = "Standard"
        guidance = "Start with small quantized models (roughly 3B–4B). Larger models may be slow or memory constrained."
    else:
        profile = "Enhanced"
        guidance = "Larger quantized models may be practical; actual capacity depends on free RAM and GPU memory."
    return HardwareProfile(
        os_name=platform.system(),
        os_version=platform.version(),
        architecture=platform.machine(),
        cpu=platform.processor() or platform.machine(),
        logical_cores=os.cpu_count() or 1,
        ram_gb=round(ram_gb, 1),
        free_disk_gb=round(free_disk_gb, 1),
        gpu=_windows_gpu_name(),
        profile=profile,
        model_guidance=guidance,
    )
