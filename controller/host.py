"""How much room this machine has left for another agent."""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from pathlib import Path

from controller.config import Alerts


@dataclass(frozen=True)
class Host:
    free_disk_gb: float
    free_memory_mb: float | None  # unknown outside Linux
    load_per_cpu: float


def measure(data_dir: Path) -> Host:
    memory = None
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                memory = int(line.split()[1]) / 1024
    except OSError:
        pass
    return Host(
        free_disk_gb=shutil.disk_usage(data_dir).free / 1e9,
        free_memory_mb=memory,
        load_per_cpu=os.getloadavg()[1] / (os.cpu_count() or 1),
    )


def shortages(host: Host, limits: Alerts) -> dict[str, str]:
    """Each resource that is past its limit, with a sentence for a person."""
    found = {}
    if host.free_disk_gb < limits.min_free_disk_gb:
        found["disk"] = (
            f"only {host.free_disk_gb:.1f} GB of disk is free;"
            f" the limit is {limits.min_free_disk_gb:g} GB"
        )
    if host.free_memory_mb is not None and host.free_memory_mb < limits.min_free_memory_mb:
        found["memory"] = (
            f"only {host.free_memory_mb:.0f} MB of memory is free;"
            f" the limit is {limits.min_free_memory_mb} MB"
        )
    if host.load_per_cpu > limits.max_load_per_cpu:
        found["load"] = (
            f"the load is {host.load_per_cpu:.1f} per CPU; the limit is {limits.max_load_per_cpu:g}"
        )
    return found
